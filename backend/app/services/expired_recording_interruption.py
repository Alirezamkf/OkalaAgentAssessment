"""Issue #141: finalize expired recording interruptions in a bounded batch.

Scope
-----
Issue #140 / #313 owns the *synchronous* recording interruption budget: a
candidate report either stays within budget or crosses it, and the crossing is
applied by that service's own reports. That leaves one case uncovered, and it is
the case this module exists for: a candidate goes offline while a recording
source is down, the cumulative pause passes the budget, and no further request
ever arrives. Nothing observes the crossing, so the attempt would stay
``In Progress`` indefinitely.

This module is the callable, bounded batch processor that catches that crossing.
It discovers attempts whose cumulative recording pause already exceeds the
budget, applies the terminal ``Interrupted`` transition durably, and then asks
Issue #135's official scoring service for the score of the attempt it just ended.

It is a service, not a scheduler. It owns no polling loop, no process lifecycle,
no interval configuration, and no startup hook: Issue #139 owns scheduling and
lifecycle integration, and the required order is this issue first, then Issue
#138. A caller invokes
:func:`~app.services.expired_recording_interruption.process_expired_recording_interruptions`
for one bounded batch and decides when to call it again.

It does not capture media, run the assessment timer, expose an endpoint, deliver
notifications, assemble or transcode media segments, or own the budget itself.

Authority
---------
* FR-23 (page 8): a webcam or screen-sharing interruption pauses the assessment
  timer and the acceptance of new answers, and the server measures the recovery
  allowance. If recovery does not occur within the allowance, the attempt becomes
  ``Interrupted`` and saved answers remain.
* FR-25 (page 9): after a terminal status other than ``Cancelled`` the attempt is
  scored. ``Interrupted`` is one of those terminal statuses, which is why scoring
  follows the transition here rather than being left to another caller.
* NFR-04 (page 12): a server-confirmed answer survives. This service reads answers
  only through the scoring service and writes none of them.
* NFR-08 (page 13): logs carry no question text, no answer, no key, no score, and
  no invitation token.

The budget is not redefined here
--------------------------------
Issue #313's approved supplement is authoritative and is **reused, never
restated**: one cumulative 120-second budget across webcam and screen-sharing
interruptions for the entire attempt, Internet outages excluded, overlapping and
touching intervals counted once, exactly 120 seconds allowed, and strictly
greater than 120 seconds meaning ``Interrupted``.

Every one of those properties lives in
:mod:`app.services.recording_interruption` and is called from here:

* :func:`~app.services.recording_interruption.load_outage_intervals` pairs the
  persisted events into intervals.
* :func:`~app.services.recording_interruption.cumulative_union_seconds` measures
  the recording union, with Internet filtered out and touching spans merged.
* :func:`~app.services.recording_interruption.exceeds_budget` is the single
  ``> 120`` boundary predicate.
* :func:`~app.services.recording_interruption._apply_budget` is the single
  ``Interrupted`` transition authority. It also stamps the terminal
  ``completed_at`` instant, so this module writes no timestamp of its own.

No per-source budget, no fresh allowance after recovery, and no second boundary
comparison is introduced. A recovered interruption is not forgotten: the union is
recomputed from the whole event log on every call, so completed interruptions keep
counting toward the same attempt-wide total.

Why the private helper is called
--------------------------------
``_apply_budget`` is module-private in the interruption service. It is called
rather than reimplemented because the alternative -- writing a second
``if exceeds_budget(...): status = INTERRUPTED`` here -- is exactly the duplicated
transition authority this issue must not create. The import is deliberate and is
the reason this module has no budget logic of its own.

Coordination with the timeout service (Issue #137)
--------------------------------------------------
An expired recording interruption must not race into ``Timed Out``. Two
mechanisms prevent it, and neither requires changing the timeout service:

* Both services take ``SELECT ... FOR UPDATE`` on the same ``assessment_attempts``
  row, so they serialize. Whichever commits first wins; the other re-reads the
  locked row, sees ``Interrupted``, and refuses. The timeout service already
  raises its lifecycle refusal for ``Interrupted``.
* The timeout service additionally refuses to time out an attempt whose recording
  sources are currently unavailable (Issue #313), which is the shape of every
  offline expired interruption.

This service therefore re-checks the status **under the lock** and only
transitions an attempt that is still ``In Progress``. It never writes a status the
timeout service owns, and the timeout service never writes ``Interrupted``.

Transaction ownership
---------------------
The terminal transition and the scoring pass are two separate units of work, for
the same reason the timeout service splits them: a scoring failure must not undo a
durable ending. The transition commits first; scoring then runs in its own
transaction and is rolled back on failure, leaving the attempt ``Interrupted`` with
a ``NULL`` score, which is exactly the state a later retry needs.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import logging
from typing import Callable

from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.services.recording_finalization import finalize_attempt_recordings
from app.services import recording_interruption
from app.services.official_score_calculation import (
    OfficialScoreCalculationError,
    calculate_official_score,
)
from app.services.recording_interruption import (
    AttemptNotFoundError,
    InterruptionSource,
    cumulative_union_duration,
    exceeds_budget,
    load_outage_intervals,
)

__all__ = [
    "AttemptNotFoundError",
    "AttemptNotExpirableError",
    "ExpiredInterruptionOutcome",
    "ExpiredInterruptionResult",
    "ExpiredInterruptionBatchResult",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_SCAN_FACTOR",
    "find_expired_attempt_ids",
    "process_expired_recording_interruption",
    "process_expired_recording_interruptions",
]

logger = logging.getLogger(__name__)

# The batch size a caller gets when it does not supply one. A scheduler supplies
# its own; this default exists so the service is usable directly and so the bound
# is stated once.
DEFAULT_BATCH_SIZE = 10

# Discovery cannot filter on the budget in SQL: the union is computed from the
# event log in Python. The scan is therefore bounded to a multiple of the batch
# size so one call cannot walk an unbounded number of attempts. Finalized attempts
# leave ``In Progress``, so a later call advances past them rather than rescanning
# the same prefix forever. The scan order is the fairness order documented on
# ``find_expired_attempt_ids``: oldest open interruption first.
DEFAULT_SCAN_FACTOR = 10
MINIMUM_SCAN_LIMIT = 100

# The events that open a recording interruption. Only these can start a pause, so
# only an attempt carrying one can have a recording union to measure. Internet
# events are deliberately absent: connectivity is not a recording source and can
# never contribute to this budget.
_RECORDING_START_EVENT_TYPES = (
    AttemptEventType.CAMERA_STOPPED,
    AttemptEventType.SCREEN_SHARE_STOPPED,
)

# Every event that participates in pairing one source's outage. The two start
# events open an outage and ``RecordingGap`` closes it. Internet events are
# excluded for the same reason as above.
_RECORDING_PAIRING_EVENT_TYPES = (
    AttemptEventType.CAMERA_STOPPED,
    AttemptEventType.SCREEN_SHARE_STOPPED,
    AttemptEventType.RECORDING_GAP,
)


class AttemptNotExpirableError(Exception):
    """The attempt's status cannot be finalized by this service.

    Raised for ``Not Started``, ``Submitted``, ``Timed Out``, and ``Cancelled``.
    This is a lifecycle refusal: the attempt is not transitioned and nothing is
    written. ``Interrupted`` is not refused -- it is the idempotent repeat, handled
    separately.
    """


class ExpiredInterruptionOutcome(str, Enum):
    """Internal outcomes; never serialize these as a public contract."""

    INTERRUPTED = "Interrupted"
    ALREADY_INTERRUPTED = "Already Interrupted"
    NOT_EXPIRED = "Not Expired"
    FAILED = "Failed"


@dataclass(frozen=True)
class ExpiredInterruptionResult:
    """The outcome of finalizing one attempt.

    Internal to the backend. It carries the persisted score columns for a caller
    that needs them, and it is never a candidate-facing payload: no endpoint
    returns it, and it holds no question content, no selected option, and no
    correctness information.

    ``transitioned`` says whether this run performed the ``In Progress`` ->
    ``Interrupted`` change; a repeat reports ``False``. ``scoring_applied`` says
    whether the scoring unit committed; when it did not, ``scoring_error_type``
    names the failure class and the two score fields are ``None`` because nothing
    was persisted by this run.
    """

    attempt_id: int
    outcome: ExpiredInterruptionOutcome
    status: AttemptStatus
    transitioned: bool
    cumulative_seconds: int
    official_score: object | None
    max_score: object | None
    scoring_applied: bool
    scoring_error_type: str | None


@dataclass(frozen=True)
class ExpiredInterruptionBatchResult:
    """The outcome of one batch run.

    ``results`` holds one entry per attempt that was discovered and processed.
    ``failed_attempt_ids`` names the attempts whose processing raised, so a caller
    can see that a failure was isolated rather than aborting the batch.
    """

    results: tuple[ExpiredInterruptionResult, ...]
    failed_attempt_ids: tuple[int, ...]

    @property
    def transitioned_count(self) -> int:
        """How many attempts this run moved to ``Interrupted``."""

        return sum(1 for result in self.results if result.transitioned)

    @property
    def processed_count(self) -> int:
        """How many attempts this run examined."""

        return len(self.results) + len(self.failed_attempt_ids)


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset. SQLite drops ``tzinfo`` on the way out, and
    this service always writes UTC, so a naive value read back from SQLite is
    attached to UTC rather than guessed at.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refreshing any instance already in the session.

    The row lock serializes this sweep against the timeout service and against the
    synchronous interruption reports, all of which lock the same row. It is taken
    before the status and the event log are read, so what this service decides on
    is the locked row and cannot change underneath it.

    ``populate_existing`` is required because the attempt may already have been
    loaded by the caller; without it SQLAlchemy would hand back the identity-map
    copy and the lock would protect a row nobody re-read.
    """

    attempt = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if attempt is None:
        raise AttemptNotFoundError("The assessment attempt does not exist.")

    return attempt


def _recording_source_expression():
    """The signal an event row belongs to, as a SQL expression.

    This mirrors :func:`~app.services.recording_interruption._event_source`: the
    two start events name their own source, and ``RecordingGap`` carries it in the
    ``source`` metadata key because webcam and screen share that event type.

    The ``CASE`` is what makes the expression portable. ``event_metadata`` is
    ``JSONB`` on PostgreSQL and plain ``JSON`` on the SQLite test harness, and
    ``as_string()`` compiles to ``->>`` on one and ``JSON_EXTRACT`` on the other,
    so no dialect-specific SQL is written here.
    """

    return case(
        (
            AttemptEvent.event_type == AttemptEventType.CAMERA_STOPPED,
            InterruptionSource.WEBCAM.value,
        ),
        (
            AttemptEvent.event_type == AttemptEventType.SCREEN_SHARE_STOPPED,
            InterruptionSource.SCREEN.value,
        ),
        else_=AttemptEvent.event_metadata["source"].as_string(),
    )


def _open_interruption_starts():
    """One row per attempt: the instant its oldest still-open outage began.

    An attempt appears here only when at least one recording source is currently
    unavailable, which is the only state in which a recording pause can still be
    growing. The instant is the earliest open start across both sources, so
    ordering by it puts the attempt that has been paused longest first.

    The pairing is done in SQL for the same reason the budget is measured in
    Python: the ``id`` tie-break is required, because ``occurred_at`` alone is not
    a total order and two events sharing a timestamp could otherwise pair
    differently between calls. ``row_number()`` over
    ``(attempt_id, source)`` ordered by ``occurred_at DESC, id DESC`` takes the
    most recent event per source; if that event is a start event, the source is
    still down. This is the same rule ``load_outage_intervals`` applies in Python,
    expressed as one window function so discovery stays a single bounded query
    rather than one read per candidate.
    """

    source = _recording_source_expression()

    latest_per_source = (
        select(
            AttemptEvent.attempt_id.label("attempt_id"),
            AttemptEvent.event_type.label("event_type"),
            AttemptEvent.occurred_at.label("occurred_at"),
            func.row_number()
            .over(
                partition_by=(AttemptEvent.attempt_id, source),
                order_by=(AttemptEvent.occurred_at.desc(), AttemptEvent.id.desc()),
            )
            .label("recency_rank"),
        )
        .where(AttemptEvent.event_type.in_(_RECORDING_PAIRING_EVENT_TYPES))
        .subquery("latest_recording_event_per_source")
    )

    return (
        select(
            latest_per_source.c.attempt_id.label("attempt_id"),
            func.min(latest_per_source.c.occurred_at).label("oldest_open_start"),
        )
        .where(latest_per_source.c.recency_rank == 1)
        .where(latest_per_source.c.event_type.in_(_RECORDING_START_EVENT_TYPES))
        .group_by(latest_per_source.c.attempt_id)
        .subquery("open_recording_interruptions")
    )


def find_expired_attempt_ids(
    db: Session,
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
    scan_limit: int | None = None,
) -> tuple[int, ...]:
    """Return ids of ``In Progress`` attempts whose recording pause is over budget.

    Read-only. The candidate set is every ``In Progress`` attempt carrying at least
    one recording interruption event. Each candidate's cumulative recording union
    is then measured with the authoritative function and compared with the
    authoritative boundary.

    Internet-only attempts are not candidates at all: they carry no recording
    event, so they cannot enter this budget. That is the approved supplement, not
    a special case added here.

    Why the ordering is not by attempt id
    -------------------------------------
    The budget cannot be filtered in SQL -- the union is a merge over the event
    log -- so the scan is bounded and the bound has to be *fair*. Ordering the
    bounded scan by ``attempt_id`` is not: a candidate who is still inside the
    budget stays ``In Progress`` and keeps its place in the queue, so a run of
    newer, still-recoverable interruptions can occupy the whole scan window on
    every poll and an older expired attempt with a higher id is never measured.

    Candidates are therefore ordered by the instant their **oldest still-open**
    recording interruption began, ascending, with ``attempt_id`` as the tie-break
    for determinism. That ordering is starvation-safe because the key is the
    quantity the budget itself consumes: a pause that is open and old has
    accumulated at least as much time as a pause that is open and new, so the
    oldest open interruptions are always measured first. An expired attempt cannot
    be pushed out of the window by newer interruptions, and the attempts that
    could occupy the window ahead of it are the ones most likely to be expired
    themselves -- each of which leaves ``In Progress`` once finalized, so it does
    not hold its place on the next poll.

    Attempts with no open interruption (every recording source recovered) sort
    last. They can only be over budget through already-closed intervals, and
    since those intervals no longer grow, they cannot be starved by anything
    newer: their union is fixed, so they are measured on the poll after the open
    ones are drained. ``attempt_id`` orders them among themselves.

    No index is added for this ordering. The candidate set is already narrowed by
    ``assessment_attempts.status`` (indexed) and by the recording event types, and
    adding a column, index, or migration is out of scope for this issue.

    Remaining limitation, stated plainly: this ordering makes starvation
    *impossible for an expired attempt*, not *bounded in wall-clock time*. If more
    than ``scan_limit`` attempts carry open interruptions older than a given
    expired one, that attempt waits behind them. It cannot wait indefinitely,
    because each of those attempts is itself at least as old and therefore also
    expired, so each is finalized on the call that measures it and leaves
    ``In Progress``. The window drains; it does not rotate forever.

    Args:
        db: The session to read through.
        now: The server instant to measure open intervals against. Defaults to the
            server clock.
        batch_size: The maximum number of expired ids to return.
        scan_limit: The maximum number of candidates to measure. Defaults to a
            bounded multiple of ``batch_size``.

    Returns:
        The expired attempt ids, in ascending id order, at most ``batch_size`` of
        them.
    """

    instant = _as_utc(now) if now is not None else _utc_now()
    limit = (
        scan_limit
        if scan_limit is not None
        else max(batch_size * DEFAULT_SCAN_FACTOR, MINIMUM_SCAN_LIMIT)
    )

    open_interruptions = _open_interruption_starts()
    candidates = (
        select(AttemptEvent.attempt_id.label("attempt_id"))
        .where(AttemptEvent.event_type.in_(_RECORDING_PAIRING_EVENT_TYPES))
        .distinct()
        .subquery("recording_candidates")
    )

    candidate_ids = db.execute(
        select(candidates.c.attempt_id)
        .join(AssessmentAttempt, AssessmentAttempt.id == candidates.c.attempt_id)
        .outerjoin(
            open_interruptions,
            open_interruptions.c.attempt_id == candidates.c.attempt_id,
        )
        .where(AssessmentAttempt.status == AttemptStatus.IN_PROGRESS)
        .order_by(
            open_interruptions.c.oldest_open_start.asc().nulls_last(),
            candidates.c.attempt_id.asc(),
        )
        .limit(limit)
    ).scalars().all()

    expired: list[int] = []
    for attempt_id in candidate_ids:
        intervals = load_outage_intervals(db, attempt_id)
        if exceeds_budget(cumulative_union_duration(intervals, instant)):
            expired.append(attempt_id)
            if len(expired) >= batch_size:
                break

    # The scan order is the fairness order, not the report order. The returned ids
    # stay ascending so a caller sees a deterministic batch and repeated polls over
    # the same set are comparable.
    return tuple(sorted(expired))


def _score_interrupted_attempt(
    db: Session,
    attempt_id: int,
) -> tuple[object | None, str | None]:
    """Score the attempt in its own transaction, containing any failure.

    Returns ``(result, error_type)``. ``result`` is Issue #135's
    ``OfficialScoreResult`` when the score committed, and ``error_type`` is the
    failure class name when it did not.

    A failure here is deliberately not raised and never reverts the terminal state.
    The ``Interrupted`` transition is already durable; turning a scoring failure
    into a failed operation would tell the caller the attempt had not been
    interrupted when it had. The score transaction is rolled back, so the attempt
    keeps its ending and its ``NULL`` score, which is exactly the state a later
    retry needs.
    """

    try:
        result = calculate_official_score(db, attempt_id)
        db.commit()
        return result, None
    except (OfficialScoreCalculationError, SQLAlchemyError) as exc:
        db.rollback()
        return None, type(exc).__name__


def _result_for(
    *,
    attempt_id: int,
    outcome: ExpiredInterruptionOutcome,
    status: AttemptStatus,
    transitioned: bool,
    cumulative_seconds: int,
    score_result: object | None,
    scoring_error_type: str | None,
) -> ExpiredInterruptionResult:
    """Assemble one result, keeping the score fields honest about what committed."""

    applied = scoring_error_type is None and score_result is not None
    return ExpiredInterruptionResult(
        attempt_id=attempt_id,
        outcome=outcome,
        status=status,
        transitioned=transitioned,
        cumulative_seconds=cumulative_seconds,
        official_score=getattr(score_result, "official_score", None) if applied else None,
        max_score=getattr(score_result, "max_score", None) if applied else None,
        scoring_applied=applied,
        scoring_error_type=scoring_error_type,
    )


def process_expired_recording_interruption(
    db: Session,
    attempt_id: int,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> ExpiredInterruptionResult:
    """Finalize one expired recording interruption and score it.

    The session must be clean: this service commits, so it owns the transaction.

    The attempt is locked, its status re-checked under the lock, and its cumulative
    recording union measured with the authoritative function. Only an attempt that
    is still ``In Progress`` **and** over budget is transitioned, through the
    authoritative ``_apply_budget`` predicate. An attempt inside the budget is
    reported as not expired and left untouched, so a candidate who recovers before
    the batch reaches them is never ended.

    The terminal transition and its ``completed_at`` stamp are both written by
    ``_apply_budget``, so this function adds no timestamp writer of its own. The
    transition is committed before scoring is invoked, which is what makes
    "scored only after the ending is durable" a property of the code order rather
    than a convention.

    Args:
        db: The session to use. No uncommitted work may be pending in it.
        attempt_id: The attempt to finalize. The id is a server-side lifecycle
            argument, not a candidate credential.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        The outcome of this run. Internal to the backend, never a candidate-facing
        payload.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        AttemptNotExpirableError: The status is ``Not Started``, ``Submitted``,
            ``Timed Out``, or ``Cancelled``. Nothing is written and scoring is
            never invoked.
        SQLAlchemyError: The transition could not be made durable. The transaction
            is rolled back and scoring is never invoked.
    """

    clock = now_fn or _utc_now
    now = _as_utc(clock())

    try:
        attempt = _lock_attempt(db, attempt_id)

        # An already interrupted attempt is the idempotent repeat. The status is
        # never rewritten, and the ending is reported as it was recorded. Scoring
        # still runs, which is what makes a retry after a scoring failure work.
        if attempt.status is AttemptStatus.INTERRUPTED:
            intervals = load_outage_intervals(db, attempt_id)
            cumulative = int(
                cumulative_union_duration(intervals, now).total_seconds()
            )
            db.rollback()

            score_result, scoring_error_type = _score_interrupted_attempt(db, attempt_id)
            if scoring_error_type is not None:
                logger.warning(
                    "expired_recording_interruption_scoring_failed status=%s "
                    "transitioned=false interrupted_durable=true error=%s",
                    AttemptStatus.INTERRUPTED.value,
                    scoring_error_type,
                )
            return _result_for(
                attempt_id=attempt_id,
                outcome=ExpiredInterruptionOutcome.ALREADY_INTERRUPTED,
                status=AttemptStatus.INTERRUPTED,
                transitioned=False,
                cumulative_seconds=cumulative,
                score_result=score_result,
                scoring_error_type=scoring_error_type,
            )

        # Every other non-running status is a different ending. Refusing here is
        # what keeps a submitted, timed-out, or cancelled attempt from being
        # re-ended by this batch.
        if attempt.status is not AttemptStatus.IN_PROGRESS:
            raise AttemptNotExpirableError(
                f"Assessment attempt {attempt.id} is {attempt.status.value}; "
                "only an In Progress attempt may be interrupted"
            )

        intervals = load_outage_intervals(db, attempt_id)
        cumulative_duration = cumulative_union_duration(intervals, now)
        cumulative = int(cumulative_duration.total_seconds())

        # Inside the budget is the ordinary running case: the attempt is untouched
        # and there is nothing to score, because it is still In Progress.
        if not exceeds_budget(cumulative_duration):
            db.rollback()
            logger.info(
                "expired_recording_interruption_not_expired status=%s "
                "cumulative_seconds=%s transitioned=false",
                AttemptStatus.IN_PROGRESS.value,
                cumulative,
            )
            return _result_for(
                attempt_id=attempt_id,
                outcome=ExpiredInterruptionOutcome.NOT_EXPIRED,
                status=AttemptStatus.IN_PROGRESS,
                transitioned=False,
                cumulative_seconds=cumulative,
                score_result=None,
                scoring_error_type=None,
            )

        # The authoritative transition. It re-evaluates the same predicate, is the
        # only writer of Interrupted in this codebase, and stamps the terminal
        # ``completed_at`` instant from the same server reading. It is committed
        # before scoring is invoked below.
        recording_interruption._apply_budget(attempt, intervals, now)
        finalize_attempt_recordings(db, attempt_id, now_fn=lambda: now)
        db.flush()
        db.commit()

        logger.info(
            "expired_recording_interruption_finalized status=%s "
            "cumulative_seconds=%s transitioned=true",
            AttemptStatus.INTERRUPTED.value,
            cumulative,
        )

    except (SQLAlchemyError, AttemptNotFoundError, AttemptNotExpirableError):
        # The ending was not recorded, so nothing may be scored. The rollback
        # leaves the attempt as it was, and the original error propagates
        # unchanged: a refusal stays a refusal and a persistence failure stays a
        # persistence failure.
        db.rollback()
        raise

    score_result, scoring_error_type = _score_interrupted_attempt(db, attempt_id)

    if scoring_error_type is not None:
        logger.warning(
            "expired_recording_interruption_scoring_failed status=%s "
            "transitioned=true interrupted_durable=true error=%s",
            AttemptStatus.INTERRUPTED.value,
            scoring_error_type,
        )

    return _result_for(
        attempt_id=attempt_id,
        outcome=ExpiredInterruptionOutcome.INTERRUPTED,
        status=AttemptStatus.INTERRUPTED,
        transitioned=True,
        cumulative_seconds=cumulative,
        score_result=score_result,
        scoring_error_type=scoring_error_type,
    )


def process_expired_recording_interruptions(
    db: Session,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    now_fn: Callable[[], datetime] | None = None,
) -> ExpiredInterruptionBatchResult:
    """Discover and finalize one bounded batch, isolating per-attempt failures.

    A failure on one attempt is rolled back and recorded, and the batch continues
    with the next attempt. That is what keeps one malformed row from starving every
    other expired attempt in the queue.

    This is the whole entry point a scheduler needs: one call, one bounded batch,
    one result. It starts no loop and schedules nothing, so Issue #139 can invoke
    it from whatever lifecycle it owns.

    Args:
        db: The session to use. Each attempt is processed and committed separately.
        batch_size: The maximum number of expired attempts to finalize.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        The batch outcome. Internal to the backend, never a candidate-facing
        payload.
    """

    clock = now_fn or _utc_now
    now = _as_utc(clock())

    expired_ids = find_expired_attempt_ids(db, now=now, batch_size=batch_size)
    logger.info(
        "expired_recording_interruption_discovery expired_count=%s batch_limit=%s",
        len(expired_ids),
        batch_size,
    )

    results: list[ExpiredInterruptionResult] = []
    failed: list[int] = []

    for attempt_id in expired_ids:
        try:
            results.append(
                process_expired_recording_interruption(
                    db, attempt_id, now_fn=now_fn
                )
            )
        except Exception as error:
            # Isolation: one attempt's failure must not stop the batch.
            db.rollback()
            failed.append(attempt_id)
            logger.error(
                "expired_recording_interruption_error attempt_id=%s error_type=%s",
                attempt_id,
                type(error).__name__,
            )

    return ExpiredInterruptionBatchResult(
        results=tuple(results),
        failed_attempt_ids=tuple(failed),
    )
