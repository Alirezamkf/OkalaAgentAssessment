"""PRD-aligned recording interruption and recovery for one assessment attempt.

Only webcam and screen-sharing outages pause the assessment timer or stop new
answer writes/navigation. Each source outage has its own server-measured
120-second recovery window. Internet events are retained as connectivity
telemetry only: they never pause the timer, consume a recording recovery window,
extend the deadline, or cause the attempt to become Interrupted.

The event log remains the source of truth. The service uses the existing
AttemptEvent and RecordingMetadata rows only; it introduces no schema, migration,
enum, constraint, index, or persistent database change. The caller owns the
transaction; this service flushes but never commits or rolls back.

The timer remains paused while at least one recording source is unavailable.
When all recording sources recover, the persisted deadline is extended once by
the union of their overlapping or touching outage intervals. A source that is
not restored within its own 120-second window makes the attempt Interrupted;
its recording metadata remains Interrupted to indicate incomplete recording.

The final processing of an outage that remains open after its recovery window is
owned by Issue #141. This service exposes the per-source expiry state for that
processor and rejects a late recovery without restoring the recording source.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.recording_metadata import RecordingMetadata, RecordingStatus

# Each individual webcam or screen-sharing outage has its own recovery window.
RECOVERY_WINDOW_SECONDS = 120


class InterruptionSource(str, Enum):
    """A required signal whose unavailability pauses the assessment.

    ``internet`` is a readiness signal tracked in the event log only. ``webcam``
    and ``screen`` are additionally recording sources with a
    ``RecordingMetadata`` row. Issue #140 forbids a third recording source, so
    this enum is the complete list and ``microphone`` is not representable.
    """

    INTERNET = "internet"
    WEBCAM = "webcam"
    SCREEN = "screen"

    @property
    def is_recording_source(self) -> bool:
        """Whether this signal also owns a ``RecordingMetadata`` row."""

        return self is not InterruptionSource.INTERNET


# The event written when a signal becomes unavailable.
_START_EVENT = {
    InterruptionSource.INTERNET: AttemptEventType.NETWORK_DISCONNECTED,
    InterruptionSource.WEBCAM: AttemptEventType.CAMERA_STOPPED,
    InterruptionSource.SCREEN: AttemptEventType.SCREEN_SHARE_STOPPED,
}

# The event written when a signal comes back. Webcam and screen share
# ``RecordingGap``; the ``source`` metadata key tells the two apart, which is why
# every start and end event carries it.
_END_EVENT = {
    InterruptionSource.INTERNET: AttemptEventType.NETWORK_RESTORED,
    InterruptionSource.WEBCAM: AttemptEventType.RECORDING_GAP,
    InterruptionSource.SCREEN: AttemptEventType.RECORDING_GAP,
}


class RecordingInterruptionError(Exception):
    """Base class for recording interruption service failures."""


class AttemptNotFoundError(RecordingInterruptionError):
    """No attempt exists with the supplied id."""


class AttemptNotInProgressError(RecordingInterruptionError):
    """The attempt is not ``In Progress`` and cannot accrue interruption time.

    Fail-closed: a terminal attempt is never reopened by a late report, and an
    attempt that has not started has no running timer to pause.
    """


class SourceNotInitializedError(RecordingInterruptionError):
    """A recording source has no ``RecordingMetadata`` row.

    Issue #116 requires initialization to create the row first. Tracking an
    interruption for a source that never started would invent a lifecycle.
    Internet is exempt: it has no recording row by design.
    """


class InconsistentSourceStateError(RecordingInterruptionError):
    """The event log and the recording status disagree about a source.

    Raised rather than repaired. Guessing which of the two is authoritative would
    silently change the recorded history of the attempt.
    """


class InterruptionOutcome(str, Enum):
    """Internal service outcomes; never serialize these as a public contract."""

    INTERRUPTED = "Interrupted"
    ALREADY_INTERRUPTED = "Already Interrupted"
    RECOVERED = "Recovered"
    ALREADY_RECOVERED = "Already Recovered"


@dataclass(frozen=True)
class OutageInterval:
    """One measured or still-open outage of a single signal.

    ``ended_at`` is ``None`` while the signal is still unavailable. An open
    interval is closed at "now" for budget purposes but is never persisted as
    closed; the recovery call is what writes the measured duration.
    """

    source: InterruptionSource
    started_at: datetime
    ended_at: datetime | None

    @property
    def open(self) -> bool:
        """Whether the signal is still unavailable."""

        return self.ended_at is None


@dataclass(frozen=True)
class InterruptionState:
    """Recording pause and connectivity snapshot for one attempt.

    cumulative_seconds is a historical reporting total of recording-only
    outage time; it is not an attempt-wide recovery allowance. remaining_seconds
    is the smallest remaining window among currently open recording sources.
    """

    attempt_id: int
    attempt_status: AttemptStatus
    cumulative_seconds: int
    remaining_seconds: int
    over_budget: bool
    open_sources: tuple[InterruptionSource, ...]
    deadline_at: datetime | None

    @property
    def open_recording_sources(self) -> tuple[InterruptionSource, ...]:
        """Currently unavailable webcam/screen sources; excludes Internet."""
        return tuple(source for source in self.open_sources if source.is_recording_source)

    @property
    def recording_paused(self) -> bool:
        """Whether a webcam or screen-sharing outage currently pauses the timer."""
        return bool(self.open_recording_sources)

    @property
    def recovered(self) -> bool:
        """Whether all required recording sources are currently available."""
        return not self.recording_paused


@dataclass(frozen=True)
class InterruptionResult:
    """The outcome of one report, plus the state it produced."""

    outcome: InterruptionOutcome
    state: InterruptionState
    deadline_extended_by: int


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset. SQLite drops ``tzinfo`` on the way out, and
    this service always writes UTC, so a naive value read back from SQLite is
    attached to UTC rather than guessed at. Without this, merging an interval read
    from SQLite against a server instant would raise on the comparison.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def exceeds_budget(elapsed_seconds: int) -> bool:
    """Whether one recording source's own recovery window has been exceeded.

    Exactly 120 seconds remains recoverable. Only a single source interval longer
    than 120 seconds is expired; separate incidents are never accumulated.
    """

    return elapsed_seconds > RECOVERY_WINDOW_SECONDS


def _merge_spans(
    spans: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Merge overlapping or touching spans into disjoint spans.

    This is the union. Three simultaneous outages produce three spans that
    collapse into one, so their shared seconds are counted once. Spans are sorted
    by start then end, and a span that begins at or before the current end extends
    it rather than opening a new one.
    """

    if not spans:
        return []

    ordered = sorted(spans, key=lambda span: (span[0], span[1]))
    merged: list[tuple[datetime, datetime]] = []
    current_start, current_end = ordered[0]

    for start, end in ordered[1:]:
        if start <= current_end:
            if end > current_end:
                current_end = end
        else:
            merged.append((current_start, current_end))
            current_start, current_end = start, end

    merged.append((current_start, current_end))
    return merged


def _span_seconds(start: datetime, end: datetime) -> int:
    """Whole seconds between two instants, floored and never negative."""

    seconds = int((_as_utc(end) - _as_utc(start)).total_seconds())
    return max(0, seconds)


def _event_source(row: object) -> InterruptionSource | None:
    """The signal an event row belongs to, or ``None`` if it is not ours.

    Webcam and screen share ``RecordingGap``, so the ``source`` metadata key is
    what distinguishes them. A row whose metadata is missing or names something
    else is not an interruption event and is skipped rather than guessed at.
    """

    event_type = row.event_type
    if event_type is AttemptEventType.NETWORK_DISCONNECTED:
        return InterruptionSource.INTERNET
    if event_type is AttemptEventType.NETWORK_RESTORED:
        return InterruptionSource.INTERNET
    if event_type is AttemptEventType.CAMERA_STOPPED:
        return InterruptionSource.WEBCAM
    if event_type is AttemptEventType.SCREEN_SHARE_STOPPED:
        return InterruptionSource.SCREEN

    metadata = row.event_metadata or {}
    raw = metadata.get("source")
    if raw is None:
        return None
    try:
        return InterruptionSource(raw)
    except ValueError:
        return None


def _is_end_event(event_type: AttemptEventType) -> bool:
    """Whether this event closes an outage rather than opening one."""

    return event_type in (
        AttemptEventType.NETWORK_RESTORED,
        AttemptEventType.RECORDING_GAP,
    )


def load_outage_intervals(
    db: Session,
    attempt_id: int,
) -> tuple[OutageInterval, ...]:
    """Read the attempt's outage intervals from the persisted event log.

    Events are ordered by ``occurred_at`` then ``id``. The ``id`` tie-break is
    required, not cosmetic: ``occurred_at`` alone is not a total order, so two
    events sharing a timestamp could otherwise pair differently between calls and
    make the budget non-deterministic.

    A start event for a signal that is already down is ignored, keeping the
    earliest start. That cannot happen through this service, which refuses a
    duplicate loss report, but a hand-written row must not corrupt the pairing.
    """

    rows = db.execute(
        select(
            AttemptEvent.id,
            AttemptEvent.event_type,
            AttemptEvent.occurred_at,
            AttemptEvent.event_metadata,
        )
        .where(AttemptEvent.attempt_id == attempt_id)
        .order_by(AttemptEvent.occurred_at.asc(), AttemptEvent.id.asc())
    ).all()

    open_starts: dict[InterruptionSource, datetime] = {}
    intervals: list[OutageInterval] = []

    for row in rows:
        source = _event_source(row)
        if source is None:
            continue
        occurred_at = _as_utc(row.occurred_at)

        if _is_end_event(row.event_type):
            started_at = open_starts.pop(source, None)
            if started_at is not None:
                intervals.append(
                    OutageInterval(
                        source=source,
                        started_at=started_at,
                        ended_at=occurred_at,
                    )
                )
            continue

        open_starts.setdefault(source, occurred_at)

    for source, started_at in open_starts.items():
        intervals.append(
            OutageInterval(source=source, started_at=started_at, ended_at=None)
        )

    intervals.sort(key=lambda interval: (interval.started_at, interval.source.value))
    return tuple(intervals)


def cumulative_union_seconds(
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> int:
    """Historical union duration of webcam/screen outages only.

    This is reporting data, not a recovery budget. Internet connectivity
    intervals are excluded entirely.
    """

    spans = [
        (interval.started_at, interval.ended_at if interval.ended_at else now)
        for interval in intervals
        if interval.source.is_recording_source
    ]
    return sum(_span_seconds(start, end) for start, end in _merge_spans(spans))



def _state_from(
    attempt: AssessmentAttempt,
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> InterruptionState:
    """Build a state snapshot with per-source recovery windows."""

    cumulative = cumulative_union_seconds(intervals, now)
    open_sources = tuple(
        sorted(
            (interval.source for interval in intervals if interval.open),
            key=lambda source: source.value,
        )
    )
    active_elapsed = [
        _span_seconds(interval.started_at, now)
        for interval in intervals
        if interval.open and interval.source.is_recording_source
    ]
    all_recording_elapsed = [
        _span_seconds(
            interval.started_at,
            interval.ended_at if interval.ended_at is not None else now,
        )
        for interval in intervals
        if interval.source.is_recording_source
    ]
    remaining = (
        max(0, RECOVERY_WINDOW_SECONDS - max(active_elapsed))
        if active_elapsed
        else RECOVERY_WINDOW_SECONDS
    )
    return InterruptionState(
        attempt_id=attempt.id,
        attempt_status=attempt.status,
        cumulative_seconds=cumulative,
        remaining_seconds=remaining,
        over_budget=any(exceeds_budget(seconds) for seconds in all_recording_elapsed),
        open_sources=open_sources,
        deadline_at=attempt.deadline_at,
    )



def _lock_running_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refusing one that cannot accrue outages.

    The row lock serializes concurrent reports for the same attempt, which is
    what makes a repeated recovery request safe: the second caller blocks, then
    re-reads the event log and sees the recovery already recorded.
    """

    attempt = db.execute(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
    ).scalar_one_or_none()

    if attempt is None:
        raise AttemptNotFoundError("The assessment attempt does not exist.")
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise AttemptNotInProgressError(
            "Recording interruption is tracked only for an In Progress attempt."
        )
    return attempt


def _recording_row(
    db: Session,
    attempt_id: int,
    source: InterruptionSource,
) -> RecordingMetadata:
    """Return the single metadata row for a recording source."""

    row = db.execute(
        select(RecordingMetadata).where(
            RecordingMetadata.attempt_id == attempt_id,
            RecordingMetadata.source == source.value,
        )
    ).scalar_one_or_none()

    if row is None:
        raise SourceNotInitializedError(
            f"The {source.value} recording source has no metadata row."
        )
    return row


def _append_event(
    db: Session,
    attempt_id: int,
    event_type: AttemptEventType,
    now: datetime,
    *,
    source: InterruptionSource,
    duration_seconds: int | None = None,
) -> AttemptEvent:
    """Persist one interruption event with a server instant.

    ``occurred_at`` is set from the server clock rather than a client value. The
    column also carries a ``server_default``; passing the server instant
    explicitly keeps the write authoritative and the ordering deterministic
    without trusting a caller.
    """

    event = AttemptEvent(
        attempt_id=attempt_id,
        event_type=event_type,
        occurred_at=now,
        duration_seconds=duration_seconds,
        event_metadata={"source": source.value},
    )
    db.add(event)
    return event


def _apply_budget(
    attempt: AssessmentAttempt,
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> None:
    """Interrupt only when an individual recording-source window has expired."""

    for interval in intervals:
        if not interval.source.is_recording_source:
            continue
        end = interval.ended_at if interval.ended_at is not None else now
        if exceeds_budget(_span_seconds(interval.started_at, end)):
            attempt.status = AttemptStatus.INTERRUPTED
            return



def report_source_unavailable(
    db: Session,
    attempt_id: int,
    source: InterruptionSource,
) -> InterruptionResult:
    """Record a signal outage; only recording sources pause the assessment.

    Internet is persisted as connectivity telemetry only. Webcam/screen sources
    transition their existing metadata row to Interrupted and open an individual
    120-second recovery window. Repeated loss reports are idempotent.
    """

    now = _utc_now()
    attempt = _lock_running_attempt(db, attempt_id)
    intervals = load_outage_intervals(db, attempt_id)

    recording_pause_already_open = any(
        interval.open and interval.source.is_recording_source
        for interval in intervals
    )
    if source.is_recording_source and not recording_pause_already_open:
        touching_pause_seconds = _recording_union_ending_at(intervals, now)
        if touching_pause_seconds and attempt.deadline_at is not None:
            # A source starts at the exact instant the previous recording pause
            # ended. Defer the prior extension so the continuous touching union
            # is extended once when the new pause finally recovers.
            attempt.deadline_at = _as_utc(attempt.deadline_at) - timedelta(
                seconds=touching_pause_seconds
            )

    already_open = any(
        interval.open and interval.source is source for interval in intervals
    )
    if already_open:
        return InterruptionResult(
            outcome=InterruptionOutcome.ALREADY_INTERRUPTED,
            state=_state_from(attempt, intervals, now),
            deadline_extended_by=0,
        )

    if source.is_recording_source:
        row = _recording_row(db, attempt_id, source)
        if row.status is RecordingStatus.INTERRUPTED:
            raise InconsistentSourceStateError(
                f"The {source.value} source is Interrupted but has no open outage."
            )
        if row.status is not RecordingStatus.RECORDING:
            raise InconsistentSourceStateError(
                f"The {source.value} source is {row.status.value}, not Recording."
            )
        row.transition_to(RecordingStatus.INTERRUPTED)

    _append_event(db, attempt_id, _START_EVENT[source], now, source=source)
    db.flush()

    intervals = load_outage_intervals(db, attempt_id)
    _apply_budget(attempt, intervals, now)
    db.flush()

    return InterruptionResult(
        outcome=InterruptionOutcome.INTERRUPTED,
        state=_state_from(attempt, intervals, now),
        deadline_extended_by=0,
    )


def report_source_recovered(
    db: Session,
    attempt_id: int,
    source: InterruptionSource,
) -> InterruptionResult:
    """Record recovery and enforce this source's own 120-second window.

    A late recording recovery is recorded for audit, but does not restore the
    recording metadata, extend the deadline, or make the attempt resumable.
    Internet recovery only closes connectivity telemetry and never affects the
    assessment timer.
    """

    now = _utc_now()
    attempt = _lock_running_attempt(db, attempt_id)
    intervals = load_outage_intervals(db, attempt_id)

    open_interval = next(
        (
            interval
            for interval in intervals
            if interval.open and interval.source is source
        ),
        None,
    )
    if open_interval is None:
        return InterruptionResult(
            outcome=InterruptionOutcome.ALREADY_RECOVERED,
            state=_state_from(attempt, intervals, now),
            deadline_extended_by=0,
        )

    gap_seconds = _span_seconds(open_interval.started_at, now)
    expired = source.is_recording_source and exceeds_budget(gap_seconds)

    if source.is_recording_source:
        row = _recording_row(db, attempt_id, source)
        if row.status is not RecordingStatus.INTERRUPTED:
            raise InconsistentSourceStateError(
                f"The {source.value} source is {row.status.value} but has an open outage."
            )

    _append_event(
        db,
        attempt_id,
        _END_EVENT[source],
        now,
        source=source,
        duration_seconds=gap_seconds,
    )
    db.flush()

    if expired:
        # Keep RecordingMetadata.Interrupted: a late recovery cannot make an
        # incomplete recording eligible for resumption.
        attempt.status = AttemptStatus.INTERRUPTED
    elif source.is_recording_source:
        _recording_row(db, attempt_id, source).transition_to(RecordingStatus.RECORDING)

    intervals = load_outage_intervals(db, attempt_id)
    extended_by = 0

    if (
        not expired
        and source.is_recording_source
        and not any(
            interval.open and interval.source.is_recording_source
            for interval in intervals
        )
    ):
        extended_by = _incident_union_seconds(intervals, open_interval.started_at)
        if extended_by and attempt.deadline_at is not None:
            attempt.deadline_at = _as_utc(attempt.deadline_at) + timedelta(
                seconds=extended_by
            )

    _apply_budget(attempt, intervals, now)
    db.flush()

    return InterruptionResult(
        outcome=(
            InterruptionOutcome.INTERRUPTED if expired else InterruptionOutcome.RECOVERED
        ),
        state=_state_from(attempt, intervals, now),
        deadline_extended_by=extended_by,
    )


def _incident_union_seconds(
    intervals: tuple[OutageInterval, ...],
    incident_anchor: datetime,
) -> int:
    """The union duration of the incident that starts at ``incident_anchor``.

    ``incident_anchor`` is the start instant of the interval that just recovered,
    so it identifies the incident rather than merely falling inside one.

    Incident boundary semantics
    ---------------------------
    Two intervals belong to the same incident when they **strictly overlap**:
    ``start < other_end and end > other_start``. Touching intervals, where one
    ends at exactly the instant the next begins, are therefore two incidents, not
    one. That is the correct boundary for a deadline extension because no instant
    of time is covered twice at a touch: the candidate was paused for the first
    interval, then paused again for the second, and each pause owes its own
    extension. Merging them would pay the first interval's seconds twice, which is
    exactly the double-counting this function must not do.

    The budget uses the opposite boundary on purpose. ``cumulative_union_seconds``
    merges touching spans, because the budget measures wall time during which at
    least one signal was down, and a hand-off from one outage to the next is
    continuous downtime. The two boundaries answer different questions and must
    not be unified.

    Why the incident is grown from a seed rather than looked up in a global merge
    ----------------------------------------------------------------------------
    Merging the whole attempt first and then locating the anchor cannot work: a
    touching pair has already collapsed into one merged span by the time the
    lookup happens, so the anchor resolves to both incidents at once. The incident
    is therefore grown outward from the seed interval, admitting only intervals
    that strictly overlap what has been collected so far. The fixed point of that
    expansion is the maximal strictly-overlapping chain containing the seed.
    """

    anchor = _as_utc(incident_anchor)
    closed = [
        (_as_utc(interval.started_at), _as_utc(interval.ended_at))
        for interval in intervals
        if interval.source.is_recording_source and interval.ended_at is not None
    ]

    # The seed is every interval that starts at the anchor. More than one can:
    # two sources can go down at the same instant, and those intervals overlap, so
    # they are one incident and all of them belong in it.
    seeds = [(start, end) for start, end in closed if start == anchor]
    if not seeds:
        # Defensive fallback for an anchor that is not an exact start instant.
        # Containment is ambiguous across a touch, so it is only used when no
        # interval starts at the anchor at all.
        seeds = [(start, end) for start, end in closed if start <= anchor <= end]
    if not seeds:
        return 0

    start = min(seed_start for seed_start, _ in seeds)
    end = max(seed_end for _, seed_end in seeds)

    # Grow to the fixed point of strict overlap. Each pass can admit an interval
    # that extends the span, which can in turn admit another, so this repeats
    # until nothing changes.
    changed = True
    while changed:
        changed = False
        for other_start, other_end in closed:
            if other_start <= end and other_end >= start:
                new_start = min(start, other_start)
                new_end = max(end, other_end)
                if (new_start, new_end) != (start, end):
                    start, end = new_start, new_end
                    changed = True

    return _span_seconds(start, end)


def _recording_union_ending_at(
    intervals: tuple[OutageInterval, ...],
    instant: datetime,
) -> int:
    """Duration of the closed recording-pause union ending at instant."""

    spans = [
        (_as_utc(interval.started_at), _as_utc(interval.ended_at))
        for interval in intervals
        if interval.source.is_recording_source and interval.ended_at is not None
    ]
    instant = _as_utc(instant)
    for start, end in _merge_spans(spans):
        if end == instant:
            return _span_seconds(start, end)
    return 0


def get_interruption_state(
    db: Session,
    attempt_id: int,
) -> InterruptionState:
    """Return recording-pause and connectivity state without writing anything.

    Read-only and deliberately available for terminal attempts as well.
    """

    now = _utc_now()
    attempt = db.execute(
        select(AssessmentAttempt).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one_or_none()

    if attempt is None:
        raise AttemptNotFoundError("The assessment attempt does not exist.")

    intervals = load_outage_intervals(db, attempt_id)
    return _state_from(attempt, intervals, now)
