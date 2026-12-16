"""Issue #140 / Issue #313: recording interruption and recovery for one attempt.

Scope
-----
This service owns the cumulative **recording** interruption budget of a running
attempt. It records when a required recording source becomes unavailable, records
when it comes back, merges the resulting outage intervals into a union, keeps the
attempt ``In Progress`` while that union is within budget, transitions it to
``Interrupted`` once the union exceeds the budget, and extends the attempt's
server-controlled deadline by the union of the recording pauses.

It does not capture media, run the assessment timer, expose an endpoint, detect an
expired budget on a schedule, deliver notifications, or transcode media. When
the budget makes the attempt terminal, it delegates stored-media finalization to
``recording_finalization``. The expired-interruption batch belongs to Issue #141;
scheduling that batch belongs to Issue #139.

Authority
---------
* FR-23 (page 8): a webcam or screen-sharing interruption pauses the assessment
  timer and the acceptance of new answers, and the server measures the recovery
  allowance. Successful recovery extends the server deadline by the actual
  recording-pause duration and records a ``RecordingGap``. If recovery does not
  occur within the allowance, the attempt becomes ``Interrupted`` and saved
  answers remain.
* Section 5.3 (page 5): network loss does not reset remaining time, and re-entry
  is allowed with the same link while the attempt is still ``In Progress`` and
  before its individual server deadline.
* Section 8 (page 11): ``NetworkDisconnected`` preserves saved answers and
  ``NetworkRestored`` permits continuation of the same attempt. These are
  connectivity events; they do not define a timer pause or a recovery interval.

The budget
----------
FR-23 (page 8) sets the recording interruption allowance at **120 seconds
cumulative across the entire attempt**, shared by webcam and screen-sharing
outages. It is one attempt-wide budget, not a per-incident and not a per-source
allowance: separate incidents accumulate, and recovery does not reset it.

The budget is **recording-only**. Internet connectivity outages are excluded from
every part of it: they do not pause the timer, do not extend the deadline, do not
consume the allowance, and cannot cause ``Interrupted``. They remain separately
tracked as connectivity telemetry, because Section 8 still requires the events.

Why the union, and not a sum
----------------------------
Webcam and screen can be down at the same instant. Summing per-source durations
would charge the candidate twice for one second of wall time. The budget is
therefore the measure of the *union* of the recording outage intervals: the total
time during which at least one recording source was unavailable. ``_merge_spans``
performs that merge, so overlapping intervals collapse instead of accumulating.

Touching intervals merge too, for both the budget and the deadline extension. If
the webcam recovers at the exact instant screen sharing becomes unavailable there
is no unpaused instant between them, so the timer pause is continuous and the
union must include both intervals exactly once. Issue #313 makes this explicit;
the earlier strict-overlap incident rule under-extended the deadline at a
source hand-off.

Why nothing is cached
---------------------
The cumulative figure is a pure function of the persisted ``AttemptEvent`` log,
recomputed on every call. There is no counter to reset and no cache to invalidate,
so re-entry, page reload, a fresh process, or a repeated recovery request all
derive the same total from the same rows. "Reconnection must never reset the
budget" therefore needs no special case: a reset would require deleting events,
and this service never deletes.

Representation, using existing fields only
------------------------------------------
No column, table, enum value, index, constraint, or migration is added. The
approved ``AttemptEvent`` mapping carries everything:

======================  ==========================  =====================  ==========================
Moment                  ``event_type``              ``duration_seconds``   ``event_metadata``
======================  ==========================  =====================  ==========================
Internet lost           ``NetworkDisconnected``     ``NULL``               ``{"source": "internet"}``
Internet back           ``NetworkRestored``         ``NULL``               ``{"source": "internet"}``
Webcam lost             ``CameraStopped``           ``NULL``               ``{"source": "webcam"}``
Screen lost             ``ScreenShareStopped``      ``NULL``               ``{"source": "screen"}``
Source recovered        ``RecordingGap``            measured seconds       ``{"source": ...}``
======================  ==========================  =====================  ==========================

``occurred_at`` is always a server instant. The typed ``duration_seconds`` column
holds the measured gap, never only JSON: ``NULL`` means "not measurable", ``0``
is a real measured zero, and a negative value is refused by
``ck_attempt_events_duration_seconds_non_negative``.

Recording status coordination (Issue #113 / Issue #116)
-------------------------------------------------------
Interruption is represented in the recording status exactly once, using the
approved six values and the approved transitions:

* a source going down transitions ``Recording -> Interrupted``;
* a successful recovery transitions ``Interrupted -> Recording``;
* recovery-window expiration and final termination are not handled here, so no
  other transition is performed;
* there is no second status dimension: the budget lives in the event log, not on
  ``RecordingMetadata``;
* a repeated loss report does not re-transition an already ``Interrupted``
  source, and a repeated recovery report does not re-transition an already
  ``Recording`` source, so neither can produce an invalid or duplicate
  transition.

Internet is a required readiness signal but is **not** a recording source. It is
tracked in the event log only; ``RecordingMetadata`` keeps exactly the two
sources ``webcam`` and ``screen``.

What callers may treat as a pause
---------------------------------
``InterruptionState.open_sources`` reports only open **recording** outages, and
``InterruptionState.recording_paused`` is the single flag a caller should gate a
candidate write on. An open Internet outage is deliberately excluded from both:
a request that has reached the backend proves the client is currently connected,
so a still-open historical ``NetworkDisconnected`` event must not block that
request after reconnection. While the client is genuinely offline it cannot
deliver a request at all, and already server-persisted answers remain preserved.

One metadata row per source
---------------------------
The existing row is updated in place. No interruption, reconnection, or recovery
creates a second row, so ``uq_recording_metadata_attempt_source`` is never
approached. Media-segment handling is explicitly outside this service.

Transaction ownership and concurrency
-------------------------------------
The caller owns the transaction: this service flushes but never commits and
never rolls back. Every mutating operation takes ``SELECT ... FOR UPDATE`` on the
``AssessmentAttempt`` row before reading or writing, matching
``recording_session.py``. The attempt row is the last step of Issue #112's
exam -> invitation -> attempt lock order, so this cannot deadlock against a
caller holding the earlier locks.

SQLite ignores ``FOR UPDATE``, so the SQLite tests prove the logic and the
idempotency rules; true concurrent serialization would need the PostgreSQL
suite, which is out of scope for this issue.

Privacy
-------
Nothing here reads or writes candidate answers, question content, or invitation
tokens. The delegated terminal finalizer handles recording bytes and private
storage references; log lines carry only the attempt id, source, and duration.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.exam import Exam
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.services.recording_finalization import finalize_attempt_recordings

# The cumulative *recording* interruption budget for the whole attempt, in
# seconds. Exactly this many seconds is still within budget; anything strictly
# beyond it is not. Kept as a module constant so the boundary is stated once and
# tested from both sides.
#
# FR-23 (page 8): 120 seconds cumulative across the attempt, shared by webcam
# and screen. Internet outages are excluded from this budget entirely.
INTERRUPTION_BUDGET_SECONDS = 120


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
        """Whether this signal also owns a ``RecordingMetadata`` row.

        Recording sources are the only signals that pause the assessment timer,
        consume the recovery budget, or extend the deadline. Internet is
        connectivity telemetry and is excluded from all three.
        """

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
    BUDGET_EXHAUSTED = "Budget Exhausted"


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
    """The persisted interruption state of one attempt, as of one server instant.

    ``cumulative_seconds`` is the whole-second projection of the union of every
    **recording** outage interval, with open intervals closed at the instant of
    the read. ``over_budget`` is evaluated against the exact union, including
    fractional seconds. Internet outages are excluded. ``remaining_seconds``
    never goes negative, so a caller cannot read a negative budget as credit.

    ``open_sources`` and ``recording_paused`` describe **recording** outages only.
    An open Internet outage is reported by neither, because it does not pause the
    timer and must not block a request that has already reached the backend.
    """

    attempt_id: int
    attempt_status: AttemptStatus
    cumulative_seconds: int
    remaining_seconds: int
    over_budget: bool
    open_sources: tuple[InterruptionSource, ...]
    deadline_at: datetime | None
    recovery_deadline_at: datetime | None
    open_connectivity_sources: tuple[InterruptionSource, ...] = ()

    @property
    def recording_paused(self) -> bool:
        """Whether a recording source is currently unavailable.

        This is the flag a candidate-facing write gate should use. It is
        deliberately narrower than ``not recovered``: an open Internet outage
        does not pause the assessment.
        """

        return bool(self.open_sources)

    @property
    def recovered(self) -> bool:
        """Whether every recording source is currently available."""

        return not self.open_sources


@dataclass(frozen=True)
class InterruptionResult:
    """The outcome of one report, plus the state it produced."""

    outcome: InterruptionOutcome
    state: InterruptionState
    deadline_extended_by: float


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


def exceeds_budget(union_seconds: int | float | timedelta) -> bool:
    """Whether a cumulative union has passed the budget.

    Strictly greater, never greater-or-equal: exactly 120 seconds is within
    budget, and the next second is not. Stated as one predicate so the boundary
    cannot drift between call sites.
    """

    budget = timedelta(seconds=INTERRUPTION_BUDGET_SECONDS)
    if isinstance(union_seconds, timedelta):
        return union_seconds > budget
    return union_seconds > INTERRUPTION_BUDGET_SECONDS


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


def _span_seconds(start: datetime, end: datetime) -> timedelta:
    """Exact duration between two instants, never negative."""

    return max(timedelta(0), _as_utc(end) - _as_utc(start))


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
) -> float:
    """The union of every **recording** interval, open ones closed at ``now``.

    Internet intervals are filtered out before the merge. They are connectivity
    telemetry: they never pause the timer, so they must never consume the
    recovery allowance or push an attempt over budget.

    The returned number preserves sub-second precision. Closing an open interval
    at the current instant makes the threshold reachable while a source is still
    down, without waiting for a recovery event that may never arrive.
    """

    return cumulative_union_duration(intervals, now).total_seconds()


def cumulative_union_duration(
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> timedelta:
    """The exact recording-only union duration, preserving datetime precision."""

    spans = [
        (interval.started_at, interval.ended_at if interval.ended_at else now)
        for interval in intervals
        if interval.source.is_recording_source
    ]
    return sum(
        (_span_seconds(start, end) for start, end in _merge_spans(spans)),
        timedelta(0),
    )


def _state_from(
    attempt: AssessmentAttempt,
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> InterruptionState:
    """Build the public state snapshot from the attempt and its intervals.

    Recording outages drive the budget and the pause flag; Internet outages are
    reported separately so a caller can observe connectivity without treating it
    as a timer pause.
    """

    cumulative = cumulative_union_duration(intervals, now)
    cumulative_whole_seconds = int(cumulative.total_seconds())
    remaining_duration = max(
        timedelta(0),
        timedelta(seconds=INTERRUPTION_BUDGET_SECONDS) - cumulative,
    )
    open_recording = tuple(
        sorted(
            (
                interval.source
                for interval in intervals
                if interval.open and interval.source.is_recording_source
            ),
            key=lambda source: source.value,
        )
    )
    open_connectivity = tuple(
        sorted(
            (
                interval.source
                for interval in intervals
                if interval.open and not interval.source.is_recording_source
            ),
            key=lambda source: source.value,
        )
    )
    recovery_deadline_at = _recovery_deadline_at(intervals, now)
    return InterruptionState(
        attempt_id=attempt.id,
        attempt_status=attempt.status,
        cumulative_seconds=cumulative_whole_seconds,
        remaining_seconds=int(remaining_duration.total_seconds()),
        over_budget=exceeds_budget(cumulative),
        open_sources=open_recording,
        deadline_at=attempt.deadline_at,
        recovery_deadline_at=recovery_deadline_at,
        open_connectivity_sources=open_connectivity,
    )


def _recovery_deadline_at(
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> datetime | None:
    """Return the server deadline for the currently open recording pause.

    The value is derived from the same merged recording intervals and 120-second
    attempt-wide budget as the interruption decision. Earlier disjoint recording
    intervals consume budget before the currently open union span; overlaps and
    touching spans remain one interval. Connectivity intervals are excluded.
    """

    spans = [
        (interval.started_at, interval.ended_at or now)
        for interval in intervals
        if interval.source.is_recording_source
    ]
    merged = _merge_spans(spans)
    active_index = next(
        (
            index
            for index in range(len(merged) - 1, -1, -1)
            if merged[index][1] == now
            and any(
                interval.open
                and interval.source.is_recording_source
                and merged[index][0] <= interval.started_at <= now
                for interval in intervals
            )
        ),
        None,
    )
    if active_index is None:
        return None

    completed_union_duration = sum(
        (_span_seconds(start, end) for start, end in merged[:active_index]),
        timedelta(0),
    )
    duration_available_at_start = max(
        timedelta(0),
        timedelta(seconds=INTERRUPTION_BUDGET_SECONDS) - completed_union_duration,
    )
    active_union_start = merged[active_index][0]
    return active_union_start + duration_available_at_start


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
) -> bool:
    """Transition the attempt to ``Interrupted`` once the union exceeds budget.

    Only the budget decides this. A detected or recovered source interruption
    never changes the attempt status on its own, and ``Cancelled`` is never used
    for this rule.

    The terminal transition also stamps the attempt's existing ``completed_at``
    column with ``now``. FR-26 (page 9) requires server-side start and end
    timestamps, and Section 6.2 (page 6) makes ``Interrupted`` a terminal status,
    so an ``Interrupted`` attempt with no end instant would be an ending with no
    recorded time. ``now`` is the same server instant the budget decision was
    made with, so the decision and the stamp are one reading rather than two, and
    nothing here reads a client-supplied time.

    This is the only writer of both the status and that instant, which is what
    lets the synchronous reports (Issue #140 / #313) and the expired-interruption
    batch (Issue #141) share one ending: neither adds a timestamp writer of its
    own.

    The stamp happens on the transition itself and nowhere else. An attempt that
    is already ``Interrupted`` is left exactly as it is, so a retry -- a repeated
    batch, a late report, or a concurrent duplicate -- cannot move an ending that
    has already been recorded. A terminal row whose ``completed_at`` is ``NULL``
    is not repaired here either: inventing an instant for it would fabricate a
    time the record never held.

    Returns:
        Whether this call performed the ``In Progress`` -> ``Interrupted``
        transition.
    """

    if not exceeds_budget(cumulative_union_duration(intervals, now)):
        return False

    # Only a running attempt may be ended. ``Interrupted`` is the idempotent
    # repeat and every other status is a different ending this rule must not
    # overwrite.
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        return False

    attempt.status = AttemptStatus.INTERRUPTED
    attempt.completed_at = now
    return True


def report_source_unavailable(
    db: Session,
    attempt_id: int,
    source: InterruptionSource,
) -> InterruptionResult:
    """Record that a required signal became unavailable.

    Writes the approved start event, transitions the recording row to
    ``Interrupted`` for a recording source, and re-evaluates the budget. A second
    report for a signal that is already down is a no-op: it writes no event and
    performs no transition, so it can neither open a second interval nor produce
    an invalid ``Interrupted -> Interrupted`` change.
    """

    now = _utc_now()
    attempt = _lock_running_attempt(db, attempt_id)
    intervals = load_outage_intervals(db, attempt_id)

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
    if _apply_budget(attempt, intervals, now):
        finalize_attempt_recordings(db, attempt_id, now_fn=lambda: now)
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
    """Record that a required signal is available again.

    Writes the approved recovery event with the measured gap in the typed
    ``duration_seconds`` column, transitions the recording row back to
    ``Recording``, and re-evaluates the budget.

    Recovery of one source closes only that source's outage. The assessment stays
    paused until both required recording sources are healthy, so the deadline is
    extended only when this recovery leaves no recording source unavailable. An
    open Internet outage does not hold the extension back: it is connectivity
    telemetry, not a recording pause.

    The extension is the union of the whole recording pause, with touching and
    overlapping intervals merged, applied so that the deadline equals the base
    deadline plus that union exactly once. See
    :func:`_recompute_deadline_for_recording_pause` for why it is recomputed
    rather than incremented per incident.

    Late recovery after the budget is exhausted is refused. Issue #313 requires
    that a recovery received after the attempt-wide cumulative budget has already
    been exceeded must not return the attempt to ``In Progress``, must not make it
    eligible to resume, and must not extend the deadline for time after the
    attempt became terminal. Such a report is answered with ``BUDGET_EXHAUSTED``
    and persists nothing: no recovery event, no recording transition, no
    extension.

    The terminal transition itself is applied on that path, because a crossing
    caused purely by elapsed time has no event of its own: the loss report
    evaluated the budget while the union was still within it, so this report is
    the first observer. It is the same ``_apply_budget`` predicate, not a second
    authority, and it stamps the terminal ``completed_at`` instant the same way.
    Issue #141 owns the bounded batch that catches a crossing with no request at
    all.

    A second report for a signal that is already up is a no-op: no event, no
    transition, no extension.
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

    # Late recovery: the budget was already exceeded while this source stayed
    # down, so the attempt has ended. Nothing is resumed and nothing is extended.
    #
    # The transition is applied here because a crossing caused purely by elapsed
    # time has no event of its own: the loss path evaluated the budget when the
    # union was still small, so nothing observed the crossing until this report
    # arrived. This is not a second transition authority -- it is the same
    # ``_apply_budget`` predicate, evaluated at the one moment a caller can
    # observe the crossing. Issue #141 owns the bounded *batch* that catches a
    # crossing with no request at all; it does not own this synchronous report.
    if exceeds_budget(cumulative_union_duration(intervals, now)):
        if _apply_budget(attempt, intervals, now):
            finalize_attempt_recordings(db, attempt_id, now_fn=lambda: now)
        db.flush()
        return InterruptionResult(
            outcome=InterruptionOutcome.BUDGET_EXHAUSTED,
            state=_state_from(attempt, intervals, now),
            deadline_extended_by=0,
        )

    gap_duration = _span_seconds(open_interval.started_at, now)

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
        # Keep the existing integer event-column contract. Interval and deadline
        # calculations use the exact server timestamps, not this whole-second field.
        duration_seconds=int(gap_duration.total_seconds()),
    )
    db.flush()

    if source.is_recording_source:
        _recording_row(db, attempt_id, source).transition_to(RecordingStatus.RECORDING)

    intervals = load_outage_intervals(db, attempt_id)
    extended_by = 0

    # The pause ends only when no *recording* source is still unavailable. An
    # open Internet outage must not hold the deadline extension back: it is
    # connectivity telemetry, and Section 8 lets the same attempt continue.
    if not any(
        interval.open and interval.source.is_recording_source
        for interval in intervals
    ):
        extended_by = _recompute_deadline_for_recording_pause(
            db, attempt, intervals, now
        )

    _apply_budget(attempt, intervals, now)
    db.flush()

    return InterruptionResult(
        outcome=InterruptionOutcome.RECOVERED,
        state=_state_from(attempt, intervals, now),
        deadline_extended_by=extended_by,
    )


def _recording_pause_union_duration(
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> timedelta:
    """The union of every recording pause, open intervals closed at ``now``.

    This is the same measure the budget uses, and it merges touching intervals as
    well as overlapping ones. A hand-off from webcam to screen with no unpaused
    instant between them is one continuous pause, so it is counted once.
    """

    spans = [
        (interval.started_at, interval.ended_at if interval.ended_at else now)
        for interval in intervals
        if interval.source.is_recording_source
    ]
    return sum(
        (_span_seconds(start, end) for start, end in _merge_spans(spans)),
        timedelta(0),
    )


def _recompute_deadline_for_recording_pause(
    db: Session,
    attempt: AssessmentAttempt,
    intervals: tuple[OutageInterval, ...],
    now: datetime,
) -> float:
    """Set the deadline to the base deadline plus the whole recording pause.

    Why the deadline is recomputed rather than incremented
    ------------------------------------------------------
    A recording pause is the union of the recording outages. The deadline must end
    up as ``base_deadline + union``, exactly once, no matter how the outages were
    interleaved or which source recovered last.

    Incrementing at each "all sources healthy" recovery cannot deliver that. A
    hand-off where the webcam recovers at the same instant the screen drops leaves
    the pause momentarily unbroken but no source healthy, so no extension is paid
    then; when the screen later recovers, the union already contains both
    intervals, so a single increment is correct. The mirrored ordering is not:
    if the webcam recovers first and the screen drops a moment later, the first
    recovery sees a healthy pair and pays the webcam interval, and the second
    recovery then pays a union that still contains that same interval, extending
    it twice.

    So the extension is expressed as an absolute value derived from persisted
    state instead of an accumulated delta. The base deadline is recovered by
    removing the pause already reflected in the current deadline, which makes the
    operation idempotent: repeating it, or running it after any ordering of
    recoveries, converges on the same instant rather than compounding.

    ``started_at`` and the exam duration are the authority for the base deadline
    (Section 5.3, page 5: the initial deadline is the server start plus the exam
    duration), and this service is the only writer of ``deadline_at`` after the
    attempt starts, so the pause already applied is exactly the pause that
    preceded the current recovery.

    Returns:
        The number of seconds this call added to the deadline, including
        fractional seconds. Zero when the
        deadline is absent or already correct.
    """

    if attempt.deadline_at is None:
        return 0

    current_deadline = _as_utc(attempt.deadline_at)
    pause_duration = _recording_pause_union_duration(intervals, now)

    base_deadline = _base_deadline(db, attempt, current_deadline, pause_duration)
    if base_deadline is None:
        # Not reachable from this caller: ``deadline_at`` is known to be non-None
        # here and ``_base_deadline`` always yields an instant. Kept for the
        # signature, and pays nothing rather than guessing a base.
        return 0

    target_deadline = base_deadline + pause_duration
    if target_deadline <= current_deadline:
        return 0

    added = (target_deadline - current_deadline).total_seconds()
    attempt.deadline_at = target_deadline
    return added


def _base_deadline(
    db: Session,
    attempt: AssessmentAttempt,
    current_deadline: datetime,
    pause_duration: timedelta,
) -> datetime | None:
    """The attempt's deadline before any recording pause was paid.

    The authoritative derivation is Section 5.3's (page 5) definition of the
    initial deadline: the persisted server start plus the exam duration. That rule
    is **restated inline** here rather than imported from the startup contract's
    ``derive_deadline()``, which is a deliberate choice about this module's import
    surface, not a guarantee: it is an independent copy of one rule, so it must be
    kept aligned with the startup orchestration contract by hand. Nothing in the
    code enforces that agreement.

    This service is the only writer of ``deadline_at`` after the attempt starts, so
    the derived instant is the base every extension is measured from.

    ``current_deadline - pause_duration`` is only a fallback for a row whose start
    or exam duration is unavailable. It is *not* preferred when both exist: on the
    first extension the current deadline does not yet include the pause, so
    subtracting it would understate the base and pay nothing.

    ``None`` is part of the signature but is not reachable from the only caller:
    ``_recompute_deadline_for_recording_pause`` returns before calling when
    ``deadline_at`` is ``None``, and the fallback below always yields an instant.
    """

    if attempt.started_at is not None:
        duration_minutes = db.execute(
            select(Exam.duration_minutes).where(Exam.id == attempt.exam_id)
        ).scalar_one_or_none()
        if duration_minutes is not None:
            return _as_utc(attempt.started_at) + timedelta(minutes=duration_minutes)

    return current_deadline - pause_duration

def get_interruption_state(
    db: Session,
    attempt_id: int,
    *,
    now: datetime | None = None,
) -> InterruptionState:
    """Return the attempt's interruption state without writing anything.

    Read-only, and deliberately not restricted to ``In Progress``: a caller
    inspecting an attempt that has already been interrupted must be able to see
    the final cumulative figure.

    ``now`` lets a caller that has already read the server clock evaluate this
    state at that same instant, so the figures it derives and the figures this
    returns describe one moment rather than two. It is never a client value: the
    only callers that pass it are server-side and pass their own clock reading.
    Omitted, the module clock is used, which is what every other caller does.
    """

    instant = _utc_now() if now is None else now
    attempt = db.execute(
        select(AssessmentAttempt).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one_or_none()

    if attempt is None:
        raise AttemptNotFoundError("The assessment attempt does not exist.")

    intervals = load_outage_intervals(db, attempt_id)
    return _state_from(attempt, intervals, instant)
