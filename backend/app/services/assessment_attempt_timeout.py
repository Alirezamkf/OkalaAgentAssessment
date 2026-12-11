"""Issue #137 / Issue #313: assessment attempt timeout service (FR-07, FR-17,
FR-22, FR-25).

Scope
-----
This service performs one attempt's timeout: it moves an ``In Progress`` attempt
whose persisted ``deadline_at`` has been reached to ``Timed Out``, stamps the
server instant on the existing ``assessment_attempts.completed_at`` column, and
then asks Issue #135's official scoring service for the score of the attempt it
just ended. Active webcam and screen rows are finalized in the same timeout
transaction before it commits; scoring remains in its existing separate
transaction.

It exposes no endpoint, adds no column, no table, no constraint, and no migration,
and it never writes, deletes, or recreates a candidate answer. The two columns it
persists are the ones already on the attempt row: ``completed_at`` for the timeout
instant and, through the scoring service, ``official_score`` and ``max_score``.

Authority
---------
* FR-07 (page 7): «با رسیدن مهلت سرور، پاسخ جدید پذیرفته نمی شود و تلاش Timed Out
  می شود.» At the server deadline no new answer is accepted and the attempt
  becomes ``Timed Out``.
* FR-17 (page 8): «زمان باقی مانده از مهلت سرور است. تایمر محلی فقط نمایش است و
  مرجع ثبت نهایی نیست.» Remaining time is derived from the server deadline; the
  client timer is display-only. The timeout instant is therefore generated here
  from the server clock and is never accepted from a caller.
* FR-22 (page 8): «رسیدن مهلت سرور هم تلاش را می بندد. بعد از وضعیت پایانی، تغییر
  پاسخ ممکن نیست.» Reaching the server deadline closes the attempt, and answer
  changes are unavailable after a terminal state.
* FR-25 (page 9): after a terminal status other than ``Cancelled`` the attempt is
  scored. ``Timed Out`` is one of those terminal statuses, which is why scoring
  follows the transition here rather than being left to another caller.
* Section 5.3 (page 5): the individual server deadline is the authority for the
  end of an attempt after it starts, and re-entry does not reset remaining time.
* Section 6.2 (pages 5-6): ``In Progress`` -> ``Timed Out`` is the only route this
  service may take. ``Not Started``, ``Submitted``, ``Interrupted``, and
  ``Cancelled`` are different endings and are refused.
* NFR-04 (page 12): a server-confirmed answer survives. This service reads answers
  only through the scoring service and writes none of them.
* NFR-08 (page 13): logs carry no question text, no answer, no key, no score, and
  no invitation token.

Coordination with a recording pause (Issue #313)
-----------------------------------------------
FR-23 (page 8) pauses the assessment timer while a webcam or screen-sharing
interruption is open, and the deadline is extended by the recording pause once the
sources recover. A paused attempt must therefore not be timed out against a
deadline that has not yet been credited.

This service therefore refuses to time out an attempt whose recording sources are
currently unavailable, reporting it as not reached.

There is a second refusal, and it is not implied by the first. The approved rule is
one cumulative 120-second budget across the whole attempt, shared by webcam and
screen sharing, with overlapping and touching intervals counted once and Internet
outages excluded. Once every source has recovered, the attempt is no longer paused
while that cumulative union may already have passed 120 seconds. An attempt in that
state has already ended by the recording rule, so ending it as ``Timed Out`` would
substitute the wrong ending. This service therefore refuses that case too, reading
the interruption service's own ``over_budget`` flag rather than recomputing the
union or holding a budget constant of its own.

Both refusals are read-only: they roll back and write nothing. The transition to
``Interrupted`` for an attempt-wide recording budget that has been exceeded belongs
to the interruption service's synchronous reports and to the expired-recording
processor (Issue #141) for the bounded batch, not here. Once recording recovers
inside the budget and the deadline has been extended, ordinary timeout processing
resumes against the corrected deadline. This is a read-only coordination check: it
adds no column, no status, and no second authority for the clock.

The over-budget-and-recovered state is not reachable through the current public
API: every path that writes an interruption event re-evaluates the budget, and a
late recovery past the budget is answered ``BUDGET_EXHAUSTED`` without returning the
attempt to running. The refusal here is therefore defense in depth against a state
that would otherwise be silently converted into the wrong ending, not a fix for a
live reachable defect.

Caller status (as of Issue #313)
--------------------------------
This service has **no production caller yet**. It is invoked only by its own test
suite; no API route, background worker, or scheduler calls it, and
``test_the_result_is_not_exposed_through_any_api_module`` asserts that no route
imports it. The expired-attempt sweep that would call it is not part of this
repository yet.

That is deliberate and is not a defect introduced here: the service was delivered
complete and tested, and wiring it is a separate concern. The consequence is that
the recording-pause coordination above is correct but currently dormant, and an
attempt whose deadline passes is not timed out by anything in this codebase. Issue
#313 does not add a caller.

The expiration condition
------------------------
An attempt is expired exactly when ``deadline_at <= server_now``. The boundary is
inclusive: a deadline that is equal to the server instant has been reached, so it
expires. The comparison is made against the **persisted** deadline, read under the
row lock, so a concurrent deadline extension either happens before this read (and
is honoured) or after the transition (and cannot resurrect a timed-out attempt).

Both sides of that comparison are read under the lock, and in that order: the row
is locked and loaded first, and only then is the server clock read. Reading the
clock before the lock would let the instant be captured while this run was still
waiting for a row another run held, so the decision would be made against a
deadline that had not been re-read yet and the stamped ``completed_at`` could
predate the state it describes. With the clock read after the lock, the single
instant that decides expiration is the same instant written to ``completed_at``,
and it is never older than the locked row it is compared against.

The clock is read on exactly one path: an ``In Progress`` attempt with a deadline
and no open recording pause, which is the only path that compares it. A refusal,
the idempotent repeat, and a paused attempt all decide from persisted state alone,
so they read no clock at all -- a repeat cannot move an ending it never measures.

A future deadline is not an error. It is the ordinary case for an attempt that is
still running, so the attempt is left exactly as it was: no status change, no
timestamp, no score, and no write at all.

Why the attempt id, and no token
--------------------------------
This is a server-side lifecycle operation, not a candidate request. It is driven by
whatever scans for expired attempts, which already knows which attempt it is
looking at, so the attempt id is the natural argument. The invitation token is
deliberately not accepted here: a token is a candidate credential, and this
service must not become a second way for a candidate to end their own attempt
early. Candidate-facing ending is Issue #133's submission, which the candidate
reaches with their token.

Missing and inconsistent state
------------------------------
Nothing is defaulted and nothing is invented:

* an ``In Progress`` attempt with ``deadline_at`` ``NULL`` has no deadline to
  compare, so the service cannot say it expired. It refuses rather than treating
  the attempt as expired or as running forever.
* a ``Timed Out`` attempt with ``completed_at`` ``NULL`` has an ending it cannot
  report, so it refuses rather than stamping a fresh instant over a missing one.
  This is the one case where a retry could otherwise move the timeout time.

Both are ``InconsistentTimeoutStateError``. Neither is repaired, because inventing
a deadline or a timestamp would fabricate the very fact the record is missing.

Transaction boundaries
----------------------
Timeout processing owns its own transaction, because it has two units of work
that must not share fate:

1. **Timeout unit.** Lock the attempt, decide, assign ``Timed Out`` and
   ``completed_at``, finalize active recording sources, flush, and commit. Once
   this commit returns, the attempt ending and recording statuses are durable.
2. **Scoring unit.** Call ``calculate_official_score``, then commit. This runs in
   a *separate* transaction, opened after the first one closed.

The separation is the requirement, not a convenience. If both units shared one
transaction, a scoring failure would roll the attempt back to ``In Progress`` and
the candidate would be able to keep answering an attempt whose time had run out.
With two boundaries, a scoring failure can only discard the score assignment: the
attempt stays ``Timed Out`` with its original ``completed_at``, and a later run
scores it.

Every path through the timeout unit ends the transaction it opened. A write path
commits; a no-op path (future deadline, already timed out) rolls back, because
there is nothing to make durable and leaving a read transaction open would hand
the caller a lock it does not know it holds.

A consequence worth stating: the session passed in must be clean. This service
commits, so any uncommitted work already pending in that session would be
committed with it. Callers hand it a session they have not written to.

Idempotency and retries
-----------------------
A second run for an already ``Timed Out`` attempt performs no transition and
reports the original ``completed_at``, so repeated or concurrent execution cannot
move the ending. Scoring still runs, because that is exactly what a retry after a
scoring failure needs, and Issue #135's calculation is a pure function of persisted
state: recomputing over the same answers and the same assignment produces the same
two numbers. There is no "already scored" marker and none is needed, which is why
no schema change is involved.

The row lock is taken before the status and the deadline are read, so two
concurrent runs for one attempt serialize: the second one blocks, then re-reads and
sees the first one's committed ending. On SQLite ``FOR UPDATE`` is a no-op, so the
SQLite tests prove the decision rules and the idempotency of repetition but not
real concurrent serialization; that would need the PostgreSQL suite.

Failure handling
----------------
* A refusal or an inconsistent state propagates unchanged. This service does not
  convert one into another, and it does not wrap it.
* A ``SQLAlchemyError`` in the timeout unit means the ending was not recorded, so
  the transaction is rolled back and the error is re-raised. Scoring never starts
  from a submission that did not land.
* A failure in the scoring unit is **not** fatal to the operation. The ending is
  already durable, so the error is contained: the score transaction is rolled back,
  the failure is logged by type only, and the result reports that scoring did not
  apply. Only the scoring unit is affected.

Privacy
-------
Nothing here reads question text, option text, correctness flags, recording data,
or the invitation token. The result carries the two score columns because the
caller is backend code that may need them, and it is explicitly not a
candidate-facing payload: no endpoint returns it, and no correct answer, answer
key, or scoring internal is part of it. Logs carry a status and two booleans.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.services.official_score_calculation import (
    OfficialScoreCalculationError,
    calculate_official_score,
)
from app.services.recording_interruption import get_interruption_state
from app.services.recording_finalization import (
    finalize_attempt_recordings,
)

__all__ = [
    "AttemptNotFoundError",
    "AttemptNotExpirableError",
    "InconsistentTimeoutStateError",
    "TimeoutProcessingError",
    "TimeoutProcessingResult",
    "process_attempt_timeout",
]

logger = logging.getLogger(__name__)


class TimeoutProcessingError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AttemptNotFoundError(TimeoutProcessingError):
    """No assessment attempt has the requested id."""


class AttemptNotExpirableError(TimeoutProcessingError):
    """The attempt's status cannot be timed out by this service.

    Raised for ``Not Started``, ``Submitted``, ``Interrupted``, and ``Cancelled``.
    This is a lifecycle refusal: the attempt is not transitioned and nothing is
    written. ``Timed Out`` is not refused -- it is the idempotent repeat, handled
    separately.
    """


class InconsistentTimeoutStateError(TimeoutProcessingError):
    """The attempt's persisted state cannot support a timeout decision.

    Two shapes, both refused rather than repaired:

    * ``In Progress`` with ``deadline_at`` ``NULL`` -- there is no deadline to
      compare, so "expired" is not a fact this record can establish.
    * ``Timed Out`` with ``completed_at`` ``NULL`` -- the ending exists but its
      instant does not, and stamping a new one would move a time that was already
      recorded.
    """


@dataclass(frozen=True)
class TimeoutProcessingResult:
    """The outcome of one timeout processing run.

    Internal to the backend. It carries the persisted score columns for a caller
    that needs them, and it is never a candidate-facing payload: no endpoint
    returns it, and it holds no attempt identifier, no question content, no
    selected option, and no correctness information.

    ``transitioned`` says whether this run performed the ``In Progress`` ->
    ``Timed Out`` change; a repeat reports ``False`` with the original
    ``timed_out_at``. ``scoring_applied`` says whether the scoring unit committed;
    when it did not, ``scoring_error_type`` names the failure class and the two
    score fields are ``None`` because nothing was persisted by this run.
    """

    status: AttemptStatus
    transitioned: bool
    timed_out_at: datetime | None
    official_score: Decimal | None
    max_score: Decimal | None
    scoring_applied: bool
    scoring_error_type: str | None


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

    The row lock serializes concurrent timeout runs for the same attempt. It is
    taken before the status and the deadline are read, so what this service decides
    on is the locked row and cannot change underneath it.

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
        raise AttemptNotFoundError(
            f"Assessment attempt {attempt_id} does not exist"
        )

    return attempt


def _apply_timeout_transition(
    db: Session,
    attempt_id: int,
    clock: Callable[[], datetime],
) -> tuple[bool, datetime | None]:
    """Perform the timeout unit and commit it, or leave the attempt untouched.

    Returns ``(transitioned, timed_out_at)``. ``timed_out_at`` is ``None`` only
    when the attempt is not timed out, which happens for exactly one reason: its
    deadline is still in the future.

    ``clock`` is the server clock callable, not a value. It is called here, after
    ``_lock_attempt`` has acquired the row lock and loaded the locked row, and
    only on the one path that compares it. The instant it returns is used for both
    the expiration comparison and ``completed_at``, so the decision and the stamp
    are the same reading rather than two.

    Every path ends the transaction this function opened -- commit for the write,
    rollback for the two no-op paths -- so the caller never inherits an open
    transaction or a lock it did not ask for.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        AttemptNotExpirableError: The status is ``Not Started``, ``Submitted``,
            ``Interrupted``, or ``Cancelled``.
        InconsistentTimeoutStateError: ``In Progress`` without a deadline, or
            ``Timed Out`` without a completion instant.
        SQLAlchemyError: The transition could not be made durable. The transaction
            is rolled back first, so the attempt is left as it was.
    """

    try:
        # The lock comes first, before any clock reading, so the instant this run
        # decides with cannot be captured while another run still holds the row.
        attempt = _lock_attempt(db, attempt_id)

        # An already timed-out attempt is the idempotent repeat. Nothing is
        # written and the original instant is reported, so a retry or a concurrent
        # duplicate cannot move the ending. No clock is read: the ending exists and
        # is reported as it was recorded.
        if attempt.status is AttemptStatus.TIMED_OUT:
            if attempt.completed_at is None:
                raise InconsistentTimeoutStateError(
                    f"Assessment attempt {attempt.id} is Timed Out without a "
                    "completion instant"
                )
            timed_out_at = _as_utc(attempt.completed_at)
            db.rollback()
            return False, timed_out_at

        # Every other non-running status is a different ending. Refusing here is
        # what keeps a submitted or interrupted attempt from being re-ended.
        if attempt.status is not AttemptStatus.IN_PROGRESS:
            raise AttemptNotExpirableError(
                f"Assessment attempt {attempt.id} is {attempt.status.value}; "
                "only an In Progress attempt may time out"
            )

        # No deadline means no fact to compare. It is not treated as expired and
        # not treated as running forever.
        if attempt.deadline_at is None:
            raise InconsistentTimeoutStateError(
                f"Assessment attempt {attempt.id} is In Progress without a deadline"
            )

        # FR-23 (page 8): a webcam or screen outage pauses the assessment timer, and
        # the deadline is credited once the sources recover. Timing out a paused
        # attempt would end it against a deadline that has not been extended yet, so
        # a paused attempt is reported as not reached and left untouched.
        #
        # The cumulative budget is the second refusal, and it is not implied by the
        # first. Once every source has recovered, ``recording_paused`` is false while
        # the attempt-wide union may already have passed 120 seconds. Such an attempt
        # has ended by the recording rule, so it must not be ended as Timed Out
        # instead. The state is read once and both conditions are decided from that
        # one reading, and ``over_budget`` is the interruption service's own
        # predicate: this service neither recomputes the union nor holds a budget
        # constant, and it applies no per-source window.
        #
        # Both refusals are read-only. Nothing is written, so this service still
        # transitions only In Progress -> Timed Out and never writes Interrupted. The
        # Interrupted transition for an over-budget attempt remains the interruption
        # service's synchronous reports and Issue #141's batch.
        interruption_state = get_interruption_state(db, attempt.id)
        if interruption_state.recording_paused or interruption_state.over_budget:
            db.rollback()
            return False, None

        # The clock is read here -- after the lock, after the locked row is loaded,
        # and immediately before the comparison it decides. One reading serves both
        # the comparison and the stamp below, so they cannot disagree.
        now = _as_utc(clock())

        # The exact condition is ``deadline_at <= now``. A deadline strictly in
        # the future leaves the attempt exactly as it was.
        if _as_utc(attempt.deadline_at) > now:
            db.rollback()
            return False, None

        # The deadline is reached or passed. Only the two clock columns and the
        # status are written; every answer row is left untouched.
        attempt.status = AttemptStatus.TIMED_OUT
        attempt.completed_at = now
        db.flush()
        # Keep recording metadata in the timeout unit: either both the attempt
        # ending and source finalization commit, or the exception rolls both back.
        finalize_attempt_recordings(db, attempt.id, now_fn=lambda: now)
        db.commit()

        logger.info(
            "assessment_attempt_timed_out status=%s transitioned=true",
            AttemptStatus.TIMED_OUT.value,
        )

        return True, now

    except Exception:
        # Any failure in the timeout unit, including an unexpected recording
        # finalization error, must discard the attempt ending and source updates.
        # The original exception propagates unchanged; a refusal stays a refusal
        # and a persistence failure stays a persistence failure.
        db.rollback()
        raise


def _score_timed_out_attempt(
    db: Session,
    attempt_id: int,
) -> tuple[object | None, str | None]:
    """Score the attempt in its own transaction, containing any failure.

    Returns ``(result, error_type)``. ``result`` is Issue #135's
    ``OfficialScoreResult`` when the score committed, and ``error_type`` is the
    failure class name when it did not.

    A failure here is deliberately not raised. The timeout is already durable, and
    turning a scoring failure into a failed operation would tell the caller the
    attempt had not timed out when it had. The score transaction is rolled back, so
    the attempt keeps its ending and its ``NULL`` score, which is exactly the state
    a later retry needs.
    """

    try:
        result = calculate_official_score(db, attempt_id)
        db.commit()
        return result, None
    except (OfficialScoreCalculationError, SQLAlchemyError) as exc:
        db.rollback()
        return None, type(exc).__name__


def process_attempt_timeout(
    db: Session,
    attempt_id: int,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> TimeoutProcessingResult:
    """End one expired attempt as ``Timed Out`` and score it.

    The session must be clean: this service commits, so it owns the transaction.
    See the module docstring for why the two units of work do not share one.

    The clock is not read here. It is handed to the timeout unit as a callable and
    read there, after the attempt row is locked, so the instant that decides
    expiration is never captured before the state it is compared against.

    Args:
        db: The session to use. No uncommitted work may be pending in it.
        attempt_id: The attempt to process. The id is a server-side lifecycle
            argument, not a candidate credential.
        now_fn: Injectable server-side UTC clock for deterministic tests. It is
            called at most once per run, and only after the row lock is held.

    Returns:
        The outcome of this run: whether the transition happened, the attempt's
        timeout instant, and whether scoring committed. Internal to the backend,
        never a candidate-facing payload.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        AttemptNotExpirableError: The status is ``Not Started``, ``Submitted``,
            ``Interrupted``, or ``Cancelled``. Nothing is written and scoring is
            never invoked.
        InconsistentTimeoutStateError: ``In Progress`` without a deadline, or
            ``Timed Out`` without a completion instant. Nothing is written.
        SQLAlchemyError: The timeout transition could not be made durable. The
            transaction is rolled back and scoring is never invoked.
    """

    clock = now_fn or _utc_now

    transitioned, timed_out_at = _apply_timeout_transition(db, attempt_id, clock)

    # A future deadline is the ordinary running case: the attempt is untouched and
    # there is nothing to score, because it is still In Progress.
    if timed_out_at is None:
        logger.info(
            "assessment_attempt_timeout_not_reached status=%s transitioned=false",
            AttemptStatus.IN_PROGRESS.value,
        )
        return TimeoutProcessingResult(
            status=AttemptStatus.IN_PROGRESS,
            transitioned=False,
            timed_out_at=None,
            official_score=None,
            max_score=None,
            scoring_applied=False,
            scoring_error_type=None,
        )

    # Scoring runs for both the fresh transition and the idempotent repeat, which
    # is what makes a retry after a scoring failure work. It never runs for a
    # refused attempt, because that path raised above.
    score_result, scoring_error_type = _score_timed_out_attempt(db, attempt_id)

    if scoring_error_type is not None:
        logger.warning(
            "assessment_attempt_timeout_scoring_failed status=%s "
            "transitioned=%s timeout_durable=true error=%s",
            AttemptStatus.TIMED_OUT.value,
            transitioned,
            scoring_error_type,
        )
        return TimeoutProcessingResult(
            status=AttemptStatus.TIMED_OUT,
            transitioned=transitioned,
            timed_out_at=timed_out_at,
            official_score=None,
            max_score=None,
            scoring_applied=False,
            scoring_error_type=scoring_error_type,
        )

    logger.info(
        "assessment_attempt_timeout_scored status=%s transitioned=%s scored=true",
        AttemptStatus.TIMED_OUT.value,
        transitioned,
    )

    return TimeoutProcessingResult(
        status=AttemptStatus.TIMED_OUT,
        transitioned=transitioned,
        timed_out_at=timed_out_at,
        official_score=score_result.official_score,
        max_score=score_result.max_score,
        scoring_applied=True,
        scoring_error_type=None,
    )
