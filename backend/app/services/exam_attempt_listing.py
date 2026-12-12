"""Issue #158: HR exam attempt listing (FR-27, FR-28).

Scope
-----
This service answers one question: which assessment attempts belong to one exam,
and what may HR see about each of them. It is a read-only loader in the same
boundary as ``exam_candidate_listing`` and ``exam_listing`` -- the API or
workflow caller authenticates and authorizes the HR actor, and this service
checks no role of its own.

What is returned
----------------
Exactly the issue's list: the attempt id, the candidate identity HR is already
permitted to see (first name, last name, email, phone), the persisted attempt
status, the persisted start and end timestamps, the net assessment duration, and
the two persisted score columns.

What is never read
------------------
Questions, options, answer keys, candidate answers, recording rows, and
recording content are outside this service's queries. The projection is an
explicit column allowlist, so a column added to a model later cannot leak by
default. Invitation tokens are not selected either, and no ORM entity is
materialized, so no lazy relationship can be triggered.

Scores
------
``official_score`` and ``max_score`` are read from ``assessment_attempts`` and
returned unchanged. Nothing here calculates, recomputes, rounds, or writes a
score: Issue #135 owns the calculation and Issues #136/#137 own when it runs.
A NULL stored score stays NULL and is never coerced to zero, because FR-25's
"an unanswered question scores zero" is a rule about questions inside one
attempt, not about a missing measurement. ``Decimal("0.00")`` is a real score
and stays distinguishable from NULL.

Net duration (FR-26, FR-28)
---------------------------
FR-28's column is the "net answering duration, without recording-stop duration",
and FR-26 says the net duration excludes recording pauses. The elapsed span is
therefore ``completed_at - started_at`` for a finished attempt and
``now - started_at`` for one still running, minus the union of the attempt's
recording-pause intervals.

Those intervals are not a table of their own: they are the persisted event pairs
``CameraStopped``/``RecordingGap`` and ``ScreenShareStopped``/``RecordingGap``
that ``recording_interruption`` already writes, distinguished by the ``source``
metadata key. This service re-reads that same log instead of inventing a second
source of truth, and it merges overlapping webcam and screen intervals before
subtracting, because the PRD's pause is cumulative across both recording
sources.

Internet outages are deliberately not subtracted. ``recording_interruption``
excludes them from the pause budget because they never stop the assessment
timer, so subtracting them here would understate the duration HR sees.

A duration is reported only when it can be derived from persisted state:
``started_at`` must exist, and a finished attempt must also have
``completed_at``. A terminal attempt with a NULL ``completed_at`` is not
backfilled and reports no duration, matching the timeout and interruption
services' refusal to invent an instant. A negative span (bad persisted data)
also reports no duration rather than a fabricated zero.

Query shape
-----------
Three statements at most, whatever the number of attempts: one exam-existence
probe, one attempt/candidate join, and one event read for every attempt in the
page. There is no per-attempt query, so the service cannot degrade into N+1.

Transaction
-----------
The caller owns the transaction. This service only reads: it never flushes,
never commits, and never rolls back.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable, Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.candidate import Candidate
from app.models.exam import Exam

__all__ = [
    "AttemptListingItem",
    "ExamAttemptListingError",
    "ExamAttemptListingNotFoundError",
    "list_exam_attempts",
]


class ExamAttemptListingError(Exception):
    """Base class for exam attempt listing failures."""


class ExamAttemptListingNotFoundError(ExamAttemptListingError):
    """No exam exists with the supplied id."""


# The event that opens a recording pause, mapped to the source it belongs to.
# The start event names the source directly.
_PAUSE_START_SOURCE = {
    AttemptEventType.CAMERA_STOPPED: "webcam",
    AttemptEventType.SCREEN_SHARE_STOPPED: "screen",
}

# Both recording sources close with the same event, so the ``source`` metadata
# key is what distinguishes them. This mirrors ``recording_interruption``.
_PAUSE_END_EVENT = AttemptEventType.RECORDING_GAP

# The only sources that pause the assessment timer. Internet is connectivity
# telemetry and is excluded from the pause entirely.
_RECORDING_SOURCES = frozenset({"webcam", "screen"})

# Statuses after which the attempt has no further elapsed time. A finished
# attempt without a persisted ``completed_at`` reports no duration.
_TERMINAL_STATUSES = frozenset(
    {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    }
)


@dataclass(frozen=True)
class AttemptListingItem:
    """The persisted attempt fields permitted in an HR listing row."""

    attempt_id: int
    candidate_id: int
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: AttemptStatus
    started_at: datetime | None
    completed_at: datetime | None
    net_duration_seconds: int | None
    official_score: Decimal | None
    max_score: Decimal | None


def list_exam_attempts(
    db: Session,
    *,
    exam_id: int,
    status: AttemptStatus | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> list[AttemptListingItem]:
    """Return the attempts of one existing exam in stable attempt-id order.

    The exam predicate is on ``AssessmentAttempt.exam_id``, so an attempt that
    belongs to another exam is never returned, and a globally shared candidate
    appears only through the attempt that was actually made on this exam. No
    exam-status filter is applied: a ``Cancelled`` exam and the attempts on it
    stay retrievable for HR review, which is what FR-27 and the issue require.

    ``status`` narrows the result to one persisted attempt status. When it is
    ``None`` every status is returned, so all six lifecycle states are
    representable in one listing.

    ``now_fn`` supplies the instant used to close a still-open recording pause
    and to measure an attempt that is still running. It exists so the caller and
    the tests can pin the clock; the default is the current UTC instant.

    Raises:
        ExamAttemptListingNotFoundError: No exam has that id.
        ValueError: ``status`` is not an attempt status.
    """

    requested_status = _coerce_status(status)
    now = _as_utc((now_fn or _utc_now)())

    with db.no_autoflush:
        if db.execute(select(Exam.id).where(Exam.id == exam_id)).scalar_one_or_none() is None:
            raise ExamAttemptListingNotFoundError(f"Exam {exam_id} does not exist")

        statement = (
            select(
                AssessmentAttempt.id,
                AssessmentAttempt.candidate_id,
                AssessmentAttempt.status,
                AssessmentAttempt.started_at,
                AssessmentAttempt.completed_at,
                AssessmentAttempt.official_score,
                AssessmentAttempt.max_score,
                Candidate.first_name,
                Candidate.last_name,
                Candidate.email,
                Candidate.phone,
            )
            .join(Candidate, Candidate.id == AssessmentAttempt.candidate_id)
            .where(AssessmentAttempt.exam_id == exam_id)
            .order_by(AssessmentAttempt.id.asc())
        )
        if requested_status is not None:
            statement = statement.where(AssessmentAttempt.status == requested_status)

        rows = db.execute(statement).all()
        pauses = _recording_pause_spans(db, [row.id for row in rows])

    items: list[AttemptListingItem] = []
    for row in rows:
        started_at = _as_utc(row.started_at) if row.started_at is not None else None
        completed_at = _as_utc(row.completed_at) if row.completed_at is not None else None
        attempt_status = AttemptStatus(row.status)

        items.append(
            AttemptListingItem(
                attempt_id=row.id,
                candidate_id=row.candidate_id,
                first_name=row.first_name,
                last_name=row.last_name,
                email=row.email,
                phone=row.phone,
                status=attempt_status,
                started_at=started_at,
                completed_at=completed_at,
                net_duration_seconds=_net_duration_seconds(
                    started_at=started_at,
                    completed_at=completed_at,
                    status=attempt_status,
                    spans=pauses.get(row.id, ()),
                    now=now,
                ),
                official_score=row.official_score,
                max_score=row.max_score,
            )
        )

    return items


def _coerce_status(status: AttemptStatus | None) -> AttemptStatus | None:
    """Accept an enum member or its exact persisted value, and nothing else."""

    if status is None or isinstance(status, AttemptStatus):
        return status
    try:
        return AttemptStatus(status)
    except ValueError:
        raise ValueError(f"{status!r} is not an attempt status") from None


def _recording_pause_spans(
    db: Session,
    attempt_ids: Iterable[int],
) -> dict[int, list[tuple[datetime, datetime | None]]]:
    """Read the recording-pause intervals of every listed attempt in one query.

    Each entry is ``(started_at, ended_at)``; ``ended_at`` is ``None`` while the
    source is still down, and the caller closes it at the attempt's own end. A
    start event for a source that is already down is ignored, keeping the
    earliest start, and an end event with no matching start is skipped rather
    than guessed at -- the same rules ``recording_interruption`` applies to this
    log.
    """

    ids = list(attempt_ids)
    if not ids:
        return {}

    rows = db.execute(
        select(
            AttemptEvent.attempt_id,
            AttemptEvent.event_type,
            AttemptEvent.occurred_at,
            AttemptEvent.event_metadata,
        )
        .where(
            AttemptEvent.attempt_id.in_(ids),
            AttemptEvent.event_type.in_((*_PAUSE_START_SOURCE, _PAUSE_END_EVENT)),
        )
        .order_by(
            AttemptEvent.attempt_id.asc(),
            AttemptEvent.occurred_at.asc(),
            AttemptEvent.id.asc(),
        )
    ).all()

    open_starts: dict[tuple[int, str], datetime] = {}
    spans: dict[int, list[tuple[datetime, datetime | None]]] = {}

    for row in rows:
        source = _pause_source(row.event_type, row.event_metadata)
        if source is None:
            continue

        key = (row.attempt_id, source)
        occurred_at = _as_utc(row.occurred_at)

        if row.event_type in _PAUSE_START_SOURCE:
            open_starts.setdefault(key, occurred_at)
            continue

        started_at = open_starts.pop(key, None)
        if started_at is None:
            continue
        spans.setdefault(row.attempt_id, []).append((started_at, occurred_at))

    for (attempt_id, _source), started_at in open_starts.items():
        spans.setdefault(attempt_id, []).append((started_at, None))

    return spans


def _pause_source(event_type: AttemptEventType, metadata: object) -> str | None:
    """The recording source a pause event belongs to, or ``None`` if it is not one."""

    if event_type in _PAUSE_START_SOURCE:
        return _PAUSE_START_SOURCE[event_type]
    if event_type is not _PAUSE_END_EVENT:
        return None

    if not isinstance(metadata, dict):
        return None
    source = metadata.get("source")
    if not isinstance(source, str) or source not in _RECORDING_SOURCES:
        return None
    return source


def _net_duration_seconds(
    *,
    started_at: datetime | None,
    completed_at: datetime | None,
    status: AttemptStatus,
    spans: Iterable[tuple[datetime, datetime | None]],
    now: datetime,
) -> int | None:
    """Whole seconds of answering time, recording pauses removed.

    Returns ``None`` when the attempt never started, when it is finished without
    a persisted end, or when the persisted span runs backwards. Sub-second
    precision is dropped by truncation, matching the whole-second event column.
    """

    if started_at is None:
        return None

    if completed_at is not None:
        end = completed_at
    elif status in _TERMINAL_STATUSES:
        return None
    else:
        end = now

    elapsed = (end - started_at).total_seconds()
    if elapsed < 0:
        return None

    net = elapsed - _union_seconds(spans, started_at, end)
    return int(net) if net > 0 else 0


def _union_seconds(
    spans: Iterable[tuple[datetime, datetime | None]],
    window_start: datetime,
    window_end: datetime,
) -> float:
    """The merged duration of the spans, clipped to the attempt's own window.

    Clipping matters for a pause that never closed: it is closed at the
    attempt's end, not at the moment of the read, so time after the attempt
    finished can never be subtracted. Overlapping webcam and screen spans are
    merged once, because the pause is cumulative across both sources.
    """

    clipped: list[tuple[datetime, datetime]] = []
    for start, stop in spans:
        span_start = max(start, window_start)
        span_end = min(stop if stop is not None else window_end, window_end)
        if span_end > span_start:
            clipped.append((span_start, span_end))

    clipped.sort()

    total = 0.0
    current_start: datetime | None = None
    current_end: datetime | None = None

    for start, stop in clipped:
        if current_end is None or start > current_end:
            if current_end is not None and current_start is not None:
                total += (current_end - current_start).total_seconds()
            current_start, current_end = start, stop
        elif stop > current_end:
            current_end = stop

    if current_end is not None and current_start is not None:
        total += (current_end - current_start).total_seconds()

    return total


def _as_utc(value: datetime) -> datetime:
    """Read a persisted timestamp as an aware UTC instant.

    SQLite returns naive datetimes and PostgreSQL returns aware ones; comparing
    the two without this would raise. The listing reports UTC instants so the
    two backends agree.
    """

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _utc_now() -> datetime:
    """The default clock for a still-running attempt."""

    return datetime.now(timezone.utc)
