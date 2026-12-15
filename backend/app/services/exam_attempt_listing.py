"""Issue #158 / Issue #163: HR exam attempt listing (FR-27, FR-28, FR-29, FR-30).

Scope
-----
This service answers one question: which assessment attempts belong to one exam,
and what may HR see about each of them. It is a read-only loader in the same
boundary as ``exam_candidate_listing`` and ``exam_listing`` -- the API or
workflow caller authenticates and authorizes the HR actor, and this service
checks no role of its own.

What is returned
----------------
Issue #158's list -- attempt id, the candidate identity HR is already permitted
to see (first name, last name, email, phone), the persisted attempt status, the
persisted start and end timestamps, the net assessment duration, and the two
persisted score columns -- extended by Issue #163 with the four independent data
dimensions FR-27 and FR-28 put in front of HR:

* recording completeness (``Complete``, ``Incomplete``, ``None``),
* the total number of recorded attempt events,
* five per-event-type counts (``TabHidden``, ``TabVisible``, ``CopyAttempt``,
  ``PasteAttempt``, ``Idle``),
* the latest persisted HR decision, its administrator identity, and the instant
  that decision was last set.

They are independent on purpose. FR-29 (page 10) separates score, event, and
recording state from the HR decision, and Issue #163 repeats it: nothing here
derives a decision from a score, an event count, or a recording classification,
and nothing here derives a score from any of them.

Recording completeness (FR-28)
------------------------------
FR-28's recording column (page 9) is ``Kamel, Naghes, ya Nadarad`` -- complete,
incomplete, or none. That three-value vocabulary is the classification below.

A source counts as *satisfied* only when its persisted ``RecordingMetadata`` row
is ``Completed``. ``Pending``, ``Starting``, ``Recording``, ``Interrupted``, and
``Failed`` are all not satisfied: a source that never finished is not a
completion, and a source that is still capturing at read time has not produced a
finished recording either.

An attempt is:

* ``Complete`` -- every required source has a persisted row and every one of
  those rows is ``Completed``.
* ``Incomplete`` -- recording was initialized (at least one required source row
  exists) but a required source is missing or a present source is not
  ``Completed``.
* ``None`` -- no persisted recording metadata for either required source.

``None`` is not a synonym for failure. ``recording_session.initialize_source``
is the only writer that creates a source row, and no column records "recording
was expected", so the existence of initialized metadata is the only persisted
signal of expectation available to a reader. Issue #163 therefore requires an
attempt with no metadata to be reported as ``None`` rather than accused of an
incomplete recording, and this service follows that: absence is classified
``None``, never ``Incomplete``.

The two required sources are not restated here. They come from
``app.schemas.recording_session.RECORDING_SOURCES``, the FR-14/FR-18 pair
(``webcam`` and ``screen``) that the initialization service writes, so this
module cannot drift from the initialization contract. ``_RECORDING_SOURCES``
below is a different set answering a different question -- which sources pause
the assessment timer -- and the two are kept apart even though their members
currently coincide.

This service never repairs, creates, transitions, or deletes recording metadata.
An attempt that is ``Incomplete`` stays ``Incomplete`` in the database; only the
reading is classified.

Event counts (Issue #163)
-------------------------
The total is the count of every persisted ``attempt_events`` row for the attempt,
so it keeps its own field and is not the sum of the five typed counters.
``TabHidden``, ``TabVisible``, ``CopyAttempt``, ``PasteAttempt``, and ``Idle`` are
counted separately, and a type with no recorded row reports ``0`` rather than
``None``, because "no tab was hidden" is a fact and not a missing measurement.

``TabVisible`` is counted as ``TabVisible``, never as ``Reentered``: Issue #18
added ``TabVisible`` as a distinct refinement of the event contract, and
``Reentered`` is a separate value with a separate meaning (a successful return to
the same attempt after an interruption). Both are ordinary members of the total.

The counts are informational. PRD section 8 (page 11) makes an event a review
signal and not proof of cheating, so these numbers feed no score, no decision,
and no suitability judgement.

HR decision (FR-29, FR-30)
--------------------------
``hr_decision`` is returned exactly as persisted, including ``Unset``. ``Unset``
is a real, readable state -- FR-30 (page 10) makes it the state of every attempt
that has not been decided -- so it is never filtered out, defaulted, or replaced.

``hr_decided_by`` and ``hr_decision_updated_at`` are returned when they are
persisted, and are ``None`` when the decision is ``Unset``.
``ck_assessment_attempts_hr_decision_consistency`` already guarantees the two
travel with a non-``Unset`` decision, so there is no fourth row shape to
represent.

The administrator is exposed as ``DecisionAdministrator``: the account id, first
name, and last name -- the fields that identify a person to an HR reader. That is
the whole identity contract. ``password_hash``, the session relationship, the
username, the role, the system-account flag, the profile image reference, the
position, and any other account column are never selected, so no unrelated
account data can reach the listing even through a projection mistake.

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

Filtering (FR-27)
-----------------
FR-27 (page 9) says HR filters the attempts by attempt status, by complete or
incomplete recording, and by HR decision. All three filters are supported and
they compose; ``None`` means "no filter" for each of them.

A filter value is accepted as the enum member or as its exact persisted string,
and anything else is refused with ``ValueError`` -- the convention
``exam_attempt_listing._coerce_status`` already set and ``hr_attempt_decision``
cites. An empty result stays an empty list.

The attribute filters are applied as ``WHERE`` clauses, so a narrowed listing
reads no more attempt rows than it returns. Recording completeness has no column
to filter on -- it is derived from at most two metadata rows per attempt -- so it
is applied after the bulk metadata read. That keeps exactly one definition of the
classification instead of a second copy in SQL that could drift from this one,
and it costs no per-attempt query.

What is never read
------------------
Questions, options, answer keys, candidate answers and their text, recording
content, and recording storage references are outside this service's queries.
``recording_metadata`` is read for ``attempt_id``, ``source``, and ``status``
only: ``storage_reference``, ``media_type``, ``file_size_bytes``, and the
recording timestamps are not selected, because the private location of a
candidate's recording is the one field the recording boundary exists to keep
out. Invitation tokens are not selected either, and no ORM entity is
materialized, so no lazy relationship can be triggered.

Query shape
-----------
Five statements at most, whatever the number of attempts: one exam-existence
probe, one attempt/candidate/administrator projection, one recording-metadata
read for every listed attempt, one grouped event-count read for every listed
attempt, and one event read for the recording pauses of every listed attempt.
Each bulk read is a single statement covering the whole page, so the service
cannot degrade into N+1. The follow-up reads are skipped entirely when the
listing is empty.

Transaction
-----------
The caller owns the transaction. This service only reads: it never flushes,
never commits, and never rolls back.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Callable, Iterable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import (
    AssessmentAttempt,
    AttemptStatus,
    HRDecision,
)
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.candidate import Candidate
from app.models.exam import Exam
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.models.user import User
from app.schemas.recording_session import RECORDING_SOURCES

__all__ = [
    "AttemptEventCounts",
    "AttemptListingItem",
    "DecisionAdministrator",
    "ExamAttemptListingError",
    "ExamAttemptListingNotFoundError",
    "RecordingCompleteness",
    "list_exam_attempts",
]


class ExamAttemptListingError(Exception):
    """Base class for exam attempt listing failures."""


class ExamAttemptListingNotFoundError(ExamAttemptListingError):
    """No exam exists with the supplied id."""


class RecordingCompleteness(str, Enum):
    """FR-28's recording column: complete, incomplete, or none.

    The three values are the PRD's own three values, and there is no fourth. This
    is a *reading* of persisted recording metadata, never a stored state: nothing
    in this module writes it back.
    """

    COMPLETE = "Complete"
    INCOMPLETE = "Incomplete"
    NONE = "None"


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

# The sources a recording must cover for an attempt to be ``Complete``. These are
# the initialization contract's own required sources (FR-14, FR-18), imported
# rather than restated, so a change there cannot leave this classification behind.
_REQUIRED_RECORDING_SOURCES: tuple[str, ...] = tuple(
    source.value for source in RECORDING_SOURCES
)

# The one persisted recording status that counts as a finished recording. Every
# other status -- Pending, Starting, Recording, Interrupted, Failed -- is not a
# completion, for the reasons in the module docstring.
_SATISFIED_RECORDING_STATUS = RecordingStatus.COMPLETED

# The five per-type counters Issue #163 requires, mapped to their field names.
# ``TabVisible`` is deliberately its own entry: it is never folded into
# ``Reentered``, which is not counted here at all.
_COUNTED_EVENT_TYPES = {
    AttemptEventType.TAB_HIDDEN: "tab_hidden_count",
    AttemptEventType.TAB_VISIBLE: "tab_visible_count",
    AttemptEventType.COPY_ATTEMPT: "copy_attempt_count",
    AttemptEventType.PASTE_ATTEMPT: "paste_attempt_count",
    AttemptEventType.IDLE: "idle_count",
}

_COUNT_FIELDS = (
    "total_event_count",
    "tab_hidden_count",
    "tab_visible_count",
    "copy_attempt_count",
    "paste_attempt_count",
    "idle_count",
)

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


def _is_count(value: object) -> bool:
    """True for a real ``int``, excluding ``bool``.

    ``bool`` is an ``int`` subclass, so ``True`` would otherwise pass as a count
    of one. A count is a row tally, never a flag.
    """

    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class AttemptEventCounts:
    """The recorded-event tallies of one attempt.

    ``total_event_count`` counts every persisted event of the attempt, so it is
    not the sum of the five typed counters: ``Reentered``, ``CameraStopped``,
    ``NetworkDisconnected``, and the rest are in the total and in no counter.

    The five typed counters are always present and always non-negative, so a type
    with no recorded row reads ``0`` rather than ``None``. The invariant is
    enforced on construction, so a half-built tally cannot be returned.
    """

    total_event_count: int
    tab_hidden_count: int
    tab_visible_count: int
    copy_attempt_count: int
    paste_attempt_count: int
    idle_count: int

    def __post_init__(self) -> None:
        for name in _COUNT_FIELDS:
            value = getattr(self, name)
            if not _is_count(value) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")


@dataclass(frozen=True)
class DecisionAdministrator:
    """The administrator who last set an attempt's HR decision.

    Only the three fields that identify a person to an HR reader are carried.
    The account's password hash, sessions, username, role, position, and profile
    image reference are never selected, so they cannot reach a listing.
    """

    user_id: int
    first_name: str
    last_name: str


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
    recording_completeness: RecordingCompleteness
    event_counts: AttemptEventCounts
    hr_decision: HRDecision
    hr_decided_by: DecisionAdministrator | None
    hr_decision_updated_at: datetime | None


def list_exam_attempts(
    db: Session,
    *,
    exam_id: int,
    status: AttemptStatus | None = None,
    recording_completeness: RecordingCompleteness | None = None,
    hr_decision: HRDecision | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> list[AttemptListingItem]:
    """Return the attempts of one existing exam in stable attempt-id order.

    The exam predicate is on ``AssessmentAttempt.exam_id``, so an attempt that
    belongs to another exam is never returned, and a globally shared candidate
    appears only through the attempt that was actually made on this exam. No
    exam-status filter is applied: a ``Cancelled`` exam and the attempts on it
    stay retrievable for HR review, which is what FR-27 and the issue require.

    ``status``, ``recording_completeness``, and ``hr_decision`` are the three
    FR-27 filters. Each is independent and ``None`` means "do not filter on this
    dimension", so the three compose and an empty result stays an empty list.
    ``hr_decision`` accepts ``Unset``, because FR-30 makes "not recorded" a state
    HR filters for rather than an absence to hide.

    ``now_fn`` supplies the instant used to close a still-open recording pause
    and to measure an attempt that is still running. It exists so the caller and
    the tests can pin the clock; the default is the current UTC instant.

    Raises:
        ExamAttemptListingNotFoundError: No exam has that id.
        ValueError: A filter value is not one of the approved values.
    """

    requested_status = _coerce_status(status)
    requested_completeness = _coerce_recording_completeness(recording_completeness)
    requested_decision = _coerce_hr_decision(hr_decision)
    now = _as_utc((now_fn or _utc_now)())

    with db.no_autoflush:
        exam_exists = db.execute(
            select(Exam.id).where(Exam.id == exam_id)
        ).scalar_one_or_none()
        if exam_exists is None:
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
                AssessmentAttempt.hr_decision,
                AssessmentAttempt.hr_decision_updated_at,
                AssessmentAttempt.hr_decided_by_id,
                Candidate.first_name,
                Candidate.last_name,
                Candidate.email,
                Candidate.phone,
                User.first_name.label("decided_by_first_name"),
                User.last_name.label("decided_by_last_name"),
            )
            .join(Candidate, Candidate.id == AssessmentAttempt.candidate_id)
            # The administrator is joined, not lazily loaded: one statement covers
            # every row, and only the two name columns leave the ``users`` table.
            .outerjoin(User, User.id == AssessmentAttempt.hr_decided_by_id)
            .where(AssessmentAttempt.exam_id == exam_id)
            .order_by(AssessmentAttempt.id.asc())
        )
        if requested_status is not None:
            statement = statement.where(AssessmentAttempt.status == requested_status)
        if requested_decision is not None:
            statement = statement.where(
                AssessmentAttempt.hr_decision == requested_decision
            )

        rows = db.execute(statement).all()
        attempt_ids = [row.id for row in rows]

        # Three bulk reads for the whole page, each skipped when the page is
        # empty. None of them is a per-attempt query.
        persisted_recordings = _recording_sources_by_attempt(db, attempt_ids)
        event_counts = _event_counts_by_attempt(db, attempt_ids)
        pauses = _recording_pause_spans(db, attempt_ids)

    items: list[AttemptListingItem] = []
    for row in rows:
        completeness = _classify_recording_completeness(
            persisted_recordings.get(row.id, {})
        )
        if (
            requested_completeness is not None
            and completeness is not requested_completeness
        ):
            continue

        started_at = _as_utc(row.started_at) if row.started_at is not None else None
        completed_at = (
            _as_utc(row.completed_at) if row.completed_at is not None else None
        )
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
                recording_completeness=completeness,
                event_counts=event_counts.get(row.id, _NO_EVENTS),
                hr_decision=HRDecision(row.hr_decision),
                hr_decided_by=_decision_administrator(row),
                hr_decision_updated_at=(
                    _as_utc(row.hr_decision_updated_at)
                    if row.hr_decision_updated_at is not None
                    else None
                ),
            )
        )

    return items


# An attempt with no recorded event of any type. A shared immutable value, because
# the tally is a value object and never mutated after construction.
_NO_EVENTS = AttemptEventCounts(
    total_event_count=0,
    tab_hidden_count=0,
    tab_visible_count=0,
    copy_attempt_count=0,
    paste_attempt_count=0,
    idle_count=0,
)


def _coerce_status(status: AttemptStatus | None) -> AttemptStatus | None:
    """Accept an enum member or its exact persisted value, and nothing else."""

    if status is None or isinstance(status, AttemptStatus):
        return status
    try:
        return AttemptStatus(status)
    except ValueError:
        raise ValueError(f"{status!r} is not an attempt status") from None


def _coerce_recording_completeness(
    completeness: RecordingCompleteness | None,
) -> RecordingCompleteness | None:
    """Accept a completeness member or its exact value, and nothing else."""

    if completeness is None or isinstance(completeness, RecordingCompleteness):
        return completeness
    try:
        return RecordingCompleteness(completeness)
    except ValueError:
        raise ValueError(f"{completeness!r} is not a recording completeness") from None


def _coerce_hr_decision(decision: HRDecision | None) -> HRDecision | None:
    """Accept an ``HRDecision`` member or its exact persisted value.

    Unlike ``hr_attempt_decision._coerce_decision``, ``Unset`` is accepted here:
    that service refuses it because it may not *record* one, while this service
    must be able to *filter* for attempts that have no decision yet.
    """

    if decision is None or isinstance(decision, HRDecision):
        return decision
    try:
        return HRDecision(decision)
    except ValueError:
        raise ValueError(f"{decision!r} is not an HR decision") from None


def _coerce_event_type(value: object) -> AttemptEventType:
    """Map a stored event type onto the approved twelve-value enum.

    ``TabHidden``, ``TabVisible``, and ``Reentered`` stay three distinct values;
    no event is rewritten into another. The error message never carries the
    offending stored value, so a malformed row cannot leak assessment data.
    """

    if isinstance(value, AttemptEventType):
        return value
    try:
        return AttemptEventType(value)
    except ValueError:
        raise ValueError(
            "a persisted attempt event has an unapproved event type"
        ) from None


def _recording_sources_by_attempt(
    db: Session,
    attempt_ids: Iterable[int],
) -> dict[int, dict[str, RecordingStatus]]:
    """Read the persisted recording status of every required source, in one query.

    Only ``attempt_id``, ``source``, and ``status`` are selected. The recording's
    storage reference, media type, size, and timestamps are not read: the private
    location of a candidate's recording is what the recording boundary exists to
    keep out of an HR listing.

    An attempt absent from the result has no recording metadata at all, which is
    the ``None`` classification rather than a failure.
    """

    ids = list(attempt_ids)
    if not ids:
        return {}

    rows = db.execute(
        select(
            RecordingMetadata.attempt_id,
            RecordingMetadata.source,
            RecordingMetadata.status,
        ).where(
            RecordingMetadata.attempt_id.in_(ids),
            RecordingMetadata.source.in_(_REQUIRED_RECORDING_SOURCES),
        )
    ).all()

    persisted: dict[int, dict[str, RecordingStatus]] = {}
    for row in rows:
        persisted.setdefault(row.attempt_id, {})[row.source] = RecordingStatus(
            row.status
        )
    return persisted


def _classify_recording_completeness(
    persisted: dict[str, RecordingStatus],
) -> RecordingCompleteness:
    """Classify one attempt's recording from its persisted source statuses.

    ``persisted`` holds only the required sources, so it is empty exactly when no
    recording metadata exists. Absence is ``None`` and never ``Incomplete``: the
    PRD has no column recording that a recording was expected, and accusing an
    attempt that never started recording of an incomplete recording would be a
    conclusion the persisted state does not support.

    ``Complete`` requires every required source to be present *and* finished. A
    present-but-unfinished source is ``Incomplete``, which is the case Issue #163
    calls out explicitly.
    """

    if not persisted:
        return RecordingCompleteness.NONE

    if all(
        persisted.get(source) is _SATISFIED_RECORDING_STATUS
        for source in _REQUIRED_RECORDING_SOURCES
    ):
        return RecordingCompleteness.COMPLETE

    return RecordingCompleteness.INCOMPLETE


def _event_counts_by_attempt(
    db: Session,
    attempt_ids: Iterable[int],
) -> dict[int, AttemptEventCounts]:
    """Tally every listed attempt's events by type, in one grouped query.

    One row per ``(attempt, event_type)`` comes back, so the total and the five
    typed counters are computed from the same read. An attempt with no events
    produces no row and is filled with zeros by the caller, which is why the
    result is keyed by the requested ids rather than by what the query returned.
    """

    ids = list(attempt_ids)
    if not ids:
        return {}

    rows = db.execute(
        select(
            AttemptEvent.attempt_id,
            AttemptEvent.event_type,
            func.count(),
        )
        .where(AttemptEvent.attempt_id.in_(ids))
        .group_by(AttemptEvent.attempt_id, AttemptEvent.event_type)
    ).all()

    totals = {attempt_id: 0 for attempt_id in ids}
    typed = {
        attempt_id: {field: 0 for field in _COUNTED_EVENT_TYPES.values()}
        for attempt_id in ids
    }

    for attempt_id, event_type, count in rows:
        resolved = _coerce_event_type(event_type)
        totals[attempt_id] += count
        field = _COUNTED_EVENT_TYPES.get(resolved)
        if field is not None:
            typed[attempt_id][field] += count

    return {
        attempt_id: AttemptEventCounts(
            total_event_count=totals[attempt_id], **typed[attempt_id]
        )
        for attempt_id in ids
    }


def _decision_administrator(row: object) -> DecisionAdministrator | None:
    """Build the decision administrator from the joined columns, when present.

    ``None`` for an ``Unset`` decision, and also for a decision whose account
    cannot be resolved to a name -- the listing reports what is available rather
    than inventing an identity or failing the whole page for one row.
    """

    user_id = getattr(row, "hr_decided_by_id", None)
    first_name = getattr(row, "decided_by_first_name", None)
    last_name = getattr(row, "decided_by_last_name", None)

    if (
        not _is_count(user_id)
        or not isinstance(first_name, str)
        or not isinstance(last_name, str)
    ):
        return None

    return DecisionAdministrator(
        user_id=user_id,
        first_name=first_name,
        last_name=last_name,
    )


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
