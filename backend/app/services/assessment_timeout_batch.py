"""Issue #138: bounded batch processing of expired assessment attempts (FR-07,
FR-17, FR-22, FR-25).

Scope
-----
Issue #137 delivered ``process_attempt_timeout``: the service that ends *one*
attempt as ``Timed Out``, stamps its ``completed_at`` instant, and scores it. It
deliberately has no production caller, so an attempt whose deadline passes is not
ended by anything in this codebase.

This module is that caller. It discovers attempts that are currently ``In
Progress`` and whose persisted server deadline has been reached, and hands each
one to Issue #137's service. It is a callable, bounded batch: a caller invokes
:func:`~app.services.assessment_timeout_batch.process_expired_attempt_timeouts`
for one batch and decides when to call it again.

It is a service, not a scheduler. It owns no polling loop, no process lifecycle,
no interval configuration, and no startup hook. Issue #139 owns scheduling and
lifecycle integration, and the required order is Issue #141 first, then this
issue.

What this module does not decide
--------------------------------
Everything that makes an attempt expired, and everything that happens once it is,
belongs to Issue #137 and is **called, never restated**:

* :func:`~app.services.assessment_attempt_timeout.process_attempt_timeout` is the
  only timeout authority: the status transition, the ``completed_at`` stamp, the
  scoring pass, and the refusal rules all live there. This module adds no second
  transition path and no timestamp writer.
* The expiration boundary (``deadline_at <= server_now``, inclusive) is decided
  there, against the deadline read under the row lock. Discovery here is a
  *pre-filter* that narrows the candidate set; it is not a second authority, and a
  candidate that survives discovery is still re-checked by the timeout service.
* The recording-pause coordination is Issue #137's own read-only check. This
  module does not re-implement it, does not compute a per-source recovery window,
  and does not decide whether a pause is still recoverable.

The recording pause, precisely
------------------------------
FR-23 (page 8) pauses the assessment timer while a webcam or screen-sharing
interruption is open, and the deadline is credited once the sources recover.

* While a recording source is **still unavailable**, Issue #137 refuses to time
  the attempt out and reports it as not reached. This module therefore never
  transitions a paused attempt to ``Timed Out``, and it does not need its own
  predicate to achieve that: it delegates, and the refusal is the existing
  behaviour.
* When the cumulative recording budget is **exceeded**, the ``Interrupted``
  transition belongs to Issue #141, not here. This module never writes
  ``Interrupted``, and Issue #137 refuses an already ``Interrupted`` attempt, so
  the two cannot overwrite each other in either order.
* After recovery, the pause is already reflected in the persisted deadline, so
  this module simply evaluates that adjusted deadline. It reads the deadline the
  database holds and never recomputes one.
* **Internet** outages are not recording pauses. They are excluded from the
  recording budget by the interruption service, so a connectivity outage neither
  extends the deadline nor suppresses timeout eligibility here.

A note on the approved budget rule
----------------------------------
Issue #138's text describes a per-source 120-second recovery window. That
interpretation is **not** implemented, here or anywhere: the approved and merged
rule is one cumulative 120-second budget across the whole attempt, shared by
webcam and screen sharing, with overlapping and touching intervals counted once,
Internet excluded, and recovery not resetting the total. That rule lives in
:mod:`app.services.recording_interruption` and is untouched by this module. This
module contains no 120-second constant and no per-source window, which is what
keeps the two from drifting apart.

Bounded discovery
-----------------
The batch size is a validated positive integer, so one run cannot load an
unbounded set of attempts. Discovery orders by ``deadline_at`` ascending, then by
attempt id, so the attempts that have been expired longest are considered first
and the ordering is deterministic across runs.

Ordering by deadline rather than by id matters for the same reason it does in
Issue #141: the scan is bounded, so the bound has to be fair. An attempt that is
still running is not a candidate at all (it is not ``In Progress`` with a reached
deadline), so it cannot hold a place in the queue, and the oldest expired attempts
cannot be pushed out of the window by newer ones.

The deadline is the ordering key, and ``deadline_at`` is nullable. An ``In
Progress`` attempt with no deadline has no fact to compare, so it is excluded from
discovery rather than sorted somewhere and then refused: Issue #137 refuses that
shape, and a batch should not spend its bounded window on rows it cannot act on.

Transaction safety
------------------
:func:`~app.services.assessment_attempt_timeout.process_attempt_timeout` owns its
transaction and commits, so the session it is handed must be clean: any
uncommitted work pending in that session would be committed with it.

Discovery here is a plain read, but a read still opens a transaction on the
session, and that transaction holds whatever the connection's isolation gives it
while the batch runs. The discovery read is therefore ended with a rollback before
the first attempt is delegated, so every delegated call starts from a clean
session and the batch never hands the timeout service a transaction it did not
open. The candidate ids are materialized into a tuple first, so ending the read
does not invalidate the work list.

Failure isolation
-----------------
One attempt's failure must not stop the batch. Each delegated call is wrapped at the
per-attempt boundary, and a failure is rolled back and recorded by attempt id and
error type only. The attempt is left exactly as it was, so the next run retries it.

The boundary catches ``Exception``, not a fixed list of known types and not
``BaseException``. A known domain refusal and an unexpected error take the same
path, so the handling of the known cases is unchanged. ``BaseException`` is
deliberately excluded: ``KeyboardInterrupt``, ``SystemExit``, and ``GeneratorExit``
are process-control signals, and swallowing one would turn a shutdown into a
recorded failed attempt.

What is deliberately *not* treated as a failure: a candidate whose deadline has
not been reached, because that is the ordinary running case and Issue #137 reports
it without raising. A refusal (``AttemptNotExpirableError``) and an inconsistent
row (``InconsistentTimeoutStateError``) are recorded as failures, because they are
states the batch could not act on and an operator should see them.

Idempotency
-----------
Repeated execution is safe because the authority is Issue #137: a second run for an
already ``Timed Out`` attempt performs no transition and reports the original
instant, and scoring is a pure function of persisted state. This module adds no
"already processed" marker, and none is needed, which is why no schema change is
involved.

Privacy
-------
Nothing here reads question text, option text, correctness flags, answer values,
recording data, or the invitation token. Discovery selects attempt ids only. The
result carries counts and attempt ids, which are server-side lifecycle identifiers
rather than candidate credentials, and it is explicitly not a candidate-facing
payload: no endpoint returns it. Logs carry counts, an attempt id, and an error
type name. A failure logs the exception's type name only, never its message, its
arguments, or a traceback.

Correlation
-----------
Issue #138 requires processing outcomes to be traceable "using the existing
application logging and correlation mechanisms". The existing mechanism is
``CorrelationIdMiddleware`` in :mod:`app.core.correlation`, and it binds an id per
**HTTP request**: it returns early for any scope whose type is not ``http``, and it
sets the context variable inside that request's lifetime.

A batch run is not a request. Invoked from a scheduler there is no HTTP scope, so no
correlation id is bound, and this module does not mint one. Inventing a request id
here would produce an identifier that is not the caller's, is not returned to
anyone, and cannot be joined to the request that caused the work.

**The batch-run correlation id therefore belongs to Issue #139**, which owns the
scheduler and lifecycle integration. Issue #138's own scope excludes scheduling, so
the run identity is the scheduler's to establish, and this module stays a callable
that inherits whatever context it is invoked in.

The exact integration requirement on #139 is:

1. Mint one id per scheduled batch run with
   ``app.core.correlation.new_correlation_id()``.
2. Bind it for the duration of the run, and reset it afterwards. That needs a
   public bind/reset helper in :mod:`app.core.correlation` rather than reaching
   into the private ``_current_correlation_id``: the module exposes
   ``new_correlation_id()`` and ``get_current_correlation_id()``, and the only
   code that sets the variable is ``CorrelationIdMiddleware``, which is
   HTTP-only. Issue #139 added that helper as
   ``app.core.correlation.bind_correlation_id``, and the scheduled worker binds
   one id per cycle with it.
3. Log the id once at run start and once at run end, so a batch can be found in the
   log by its id alone. The standard log format does not render a ``ContextVar``,
   so the scheduler passes the id explicitly in each record's ``extra`` mapping;
   the binding is what lets a record emitted from inside this module be joined to
   the cycle by a formatter that does read the context.

This module needs no change to satisfy that, and it adds no correlation machinery of
its own: it logs through the module logger, so a bound id is attached by whatever
handler formats the record. Nothing is persisted, and no column, table, or
configuration key is added for correlation.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import load_assessment_timeout_batch_size
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.services.assessment_attempt_timeout import (
    TimeoutProcessingResult,
    process_attempt_timeout,
)

__all__ = [
    "DEFAULT_BATCH_SIZE",
    "ExpiredAttemptBatchResult",
    "ExpiredAttemptOutcome",
    "ExpiredAttemptResult",
    "find_expired_attempt_ids",
    "process_expired_attempt_timeouts",
]

logger = logging.getLogger(__name__)

# The batch size a caller gets when it does not supply one. A scheduler supplies
# its own; this default exists so the service is usable directly and so the bound
# is stated once. It is read from configuration, never hard-coded at the call site.
DEFAULT_BATCH_SIZE = load_assessment_timeout_batch_size()


class ExpiredAttemptOutcome(str, Enum):
    """Internal outcome labels; never serialize these as a public contract."""

    TIMED_OUT = "Timed Out"
    ALREADY_TIMED_OUT = "Already Timed Out"
    NOT_REACHED = "Not Reached"
    FAILED = "Failed"


@dataclass(frozen=True)
class ExpiredAttemptResult:
    """The outcome of processing one discovered attempt.

    Internal to the backend. It carries the attempt id and the outcome, and it is
    never a candidate-facing payload: it holds no question content, no selected
    option, no answer value, and no correctness information.

    ``transitioned`` says whether this run performed the ``In Progress`` ->
    ``Timed Out`` change; a repeat reports ``False``. ``error_type`` names the
    failure class when the attempt could not be processed, so a caller can see that
    a failure was isolated rather than aborting the batch.
    """

    attempt_id: int
    outcome: ExpiredAttemptOutcome
    status: AttemptStatus | None
    transitioned: bool
    scoring_applied: bool
    error_type: str | None


@dataclass(frozen=True)
class ExpiredAttemptBatchResult:
    """The outcome of one batch run.

    ``results`` holds one entry per attempt that was discovered and processed, in
    discovery order. ``failed_attempt_ids`` names the attempts whose processing
    raised, so a caller can see that a failure was isolated.

    The counts are the useful part for a caller that only wants to know what
    happened: how many attempts were examined, how many were actually transitioned,
    and how many failed.
    """

    results: tuple[ExpiredAttemptResult, ...]
    failed_attempt_ids: tuple[int, ...]

    @property
    def processed_count(self) -> int:
        """How many attempts this run examined."""

        return len(self.results) + len(self.failed_attempt_ids)

    @property
    def transitioned_count(self) -> int:
        """How many attempts this run moved to ``Timed Out``."""

        return sum(1 for result in self.results if result.transitioned)

    @property
    def failed_count(self) -> int:
        """How many attempts this run could not process."""

        return len(self.failed_attempt_ids)


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset. SQLite drops ``tzinfo`` on the way out, and
    this service always compares against UTC, so a naive value read back from
    SQLite is attached to UTC rather than guessed at.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _validated_batch_size(batch_size: int) -> int:
    """Reject a batch size that would make the scan unbounded or meaningless.

    A non-positive value is a configuration error, not an empty batch: it must be
    reported rather than silently turned into "process nothing" or "process
    everything".
    """

    if isinstance(batch_size, bool) or not isinstance(batch_size, int):
        raise ValueError("batch_size must be a positive integer")
    if batch_size <= 0:
        raise ValueError("batch_size must be a positive integer")
    return batch_size


def find_expired_attempt_ids(
    db: Session,
    *,
    now: datetime | None = None,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> tuple[int, ...]:
    """Return ids of ``In Progress`` attempts whose deadline has been reached.

    Read-only. This is a pre-filter, not the expiration authority: it narrows the
    candidate set to the attempts that are worth handing to Issue #137, which then
    re-checks the deadline under the row lock and decides.

    The filter is ``status == In Progress`` and ``deadline_at <= now``. A future
    deadline is excluded, and so is an attempt with no deadline at all, because
    neither is a fact this query can establish as expired. Every other status is
    excluded too: a ``Submitted``, ``Timed Out``, ``Interrupted``, or ``Cancelled``
    attempt is a different ending and is not this batch's to touch.

    Args:
        db: The session to read through.
        now: The server instant to compare deadlines against. Defaults to the
            server clock.
        batch_size: The maximum number of ids to return.

    Returns:
        The expired attempt ids, ordered by deadline then id, at most
        ``batch_size`` of them.
    """

    limit = _validated_batch_size(batch_size)
    instant = _as_utc(now) if now is not None else _utc_now()

    return tuple(
        db.execute(
            select(AssessmentAttempt.id)
            .where(AssessmentAttempt.status == AttemptStatus.IN_PROGRESS)
            .where(AssessmentAttempt.deadline_at.is_not(None))
            .where(AssessmentAttempt.deadline_at <= instant)
            .order_by(
                AssessmentAttempt.deadline_at.asc(),
                AssessmentAttempt.id.asc(),
            )
            .limit(limit)
        )
        .scalars()
        .all()
    )


def _result_from(
    attempt_id: int,
    outcome: ExpiredAttemptOutcome,
    result: TimeoutProcessingResult,
) -> ExpiredAttemptResult:
    """Assemble one result from Issue #137's outcome."""

    return ExpiredAttemptResult(
        attempt_id=attempt_id,
        outcome=outcome,
        status=result.status,
        transitioned=result.transitioned,
        scoring_applied=result.scoring_applied,
        error_type=result.scoring_error_type,
    )


def _outcome_for(result: TimeoutProcessingResult) -> ExpiredAttemptOutcome:
    """Map Issue #137's outcome onto this batch's vocabulary.

    ``transitioned`` is the fresh transition; a ``Timed Out`` attempt that was not
    transitioned by this run is the idempotent repeat; anything else that came back
    without an instant is an attempt whose deadline had not been reached.
    """

    if result.transitioned:
        return ExpiredAttemptOutcome.TIMED_OUT
    if result.status is AttemptStatus.TIMED_OUT:
        return ExpiredAttemptOutcome.ALREADY_TIMED_OUT
    return ExpiredAttemptOutcome.NOT_REACHED


def process_expired_attempt_timeouts(
    db: Session,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    now_fn: Callable[[], datetime] | None = None,
) -> ExpiredAttemptBatchResult:
    """Discover and time out one bounded batch, isolating per-attempt failures.

    Each attempt is delegated to Issue #137's ``process_attempt_timeout``, which
    owns its transaction and commits. The session must therefore be clean when this
    function is called, and it is left clean between attempts: discovery's read
    transaction is rolled back before the first delegation, and every failure is
    rolled back before the batch continues.

    A failure on one attempt is recorded and the batch continues with the next
    attempt. That is what keeps one bad row from starving every other expired
    attempt in the queue.

    This is the whole entry point a scheduler needs: one call, one bounded batch,
    one result. It starts no loop and schedules nothing, so Issue #139 can invoke
    it from whatever lifecycle it owns.

    Args:
        db: The session to use. No uncommitted work may be pending in it.
        batch_size: The maximum number of expired attempts to process. Must be a
            positive integer.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        The batch outcome. Internal to the backend, never a candidate-facing
        payload.

    Raises:
        ValueError: ``batch_size`` is not a positive integer. Raised before any
            read or write, so a misconfigured run does nothing at all.
    """

    limit = _validated_batch_size(batch_size)
    clock = now_fn or _utc_now

    # Discovery is a read, but a read still opens a transaction. It is ended here,
    # before the first delegation, so the timeout service is never handed a
    # transaction this batch opened. The ids are materialized first so ending the
    # read does not invalidate the work list.
    expired_ids = find_expired_attempt_ids(db, now=clock(), batch_size=limit)
    db.rollback()

    logger.info(
        "assessment_timeout_batch_discovery expired_count=%s batch_limit=%s",
        len(expired_ids),
        limit,
    )

    results: list[ExpiredAttemptResult] = []
    failed: list[int] = []

    for attempt_id in expired_ids:
        try:
            result = process_attempt_timeout(db, attempt_id, now_fn=now_fn)
        except Exception as error:
            # Isolation: one attempt's failure must not stop the batch, whether the
            # failure is a known domain refusal or something unexpected. The boundary
            # is ``Exception``, deliberately not ``BaseException``: ``KeyboardInterrupt``,
            # ``SystemExit``, and ``GeneratorExit`` are process-control signals, and a
            # shutdown must never be recorded as a failed attempt or hidden from the
            # caller by a loop that keeps going.
            #
            # The known domain errors and ``SQLAlchemyError`` already took exactly this
            # path, so widening the type changes nothing about them: same rollback, same
            # single append, same type-only log, same skip. It only stops an unexpected
            # error from abandoning the attempts that have not been reached yet.
            #
            # The timeout service already rolled its own transaction back; this
            # rollback is the belt to that braces, so the next attempt starts from a
            # clean session whatever the failure left behind.
            db.rollback()
            failed.append(attempt_id)
            # The type name only. The message, the arguments, and the traceback are
            # not logged: an unexpected error can carry a query fragment, a value from
            # the row, or a path, and none of that belongs in an operational log.
            logger.error(
                "assessment_timeout_batch_error attempt_id=%s error_type=%s",
                attempt_id,
                type(error).__name__,
            )
            continue

        outcome = _outcome_for(result)
        results.append(_result_from(attempt_id, outcome, result))

        logger.info(
            "assessment_timeout_batch_processed attempt_id=%s outcome=%s "
            "transitioned=%s scored=%s",
            attempt_id,
            outcome,
            result.transitioned,
            result.scoring_applied,
        )

    logger.info(
        "assessment_timeout_batch_complete processed=%s transitioned=%s failed=%s",
        len(results) + len(failed),
        sum(1 for result in results if result.transitioned),
        len(failed),
    )

    return ExpiredAttemptBatchResult(
        results=tuple(results),
        failed_attempt_ids=tuple(failed),
    )
