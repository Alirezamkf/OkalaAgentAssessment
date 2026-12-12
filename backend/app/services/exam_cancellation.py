"""Exam cancellation service (Issue #154).

This module owns the two lifecycle writes that cancelling an exam performs: the
exam moves to ``Cancelled``, and every attempt that is still open moves to
``Cancelled`` with it. Like every other service in ``app/services/``, it does not
own the transaction: it flushes and returns, and the caller commits after it
returns successfully.

The governing PRD rules
-----------------------
* **FR-01** (page 6, section 7.1) - before the first attempt enters
  ``In Progress`` HR may change the questions, the duration, and the window;
  after that they are locked. Cancelling stays possible after the lock, so this
  service never consults the FR-01 lock and never refuses a cancellation because
  an attempt has started.
* **FR-25** (page 9) - the official score is the sum over the questions for a
  terminal status other than ``Cancelled``. ``Cancelled`` has no score at all.
  This service therefore writes no score and leaves any existing score alone.
* **FR-30** (page 10) - an HR decision is recordable only for ``Submitted``,
  ``Timed Out``, and ``Interrupted``. ``Not Started``, ``In Progress``, and
  ``Cancelled`` stay "not recorded", so this service never touches
  ``hr_decision``.
* **Section 5.1 step 7** (page 4) - while no attempt has started, HR may revert
  the publication and pull the invitations. Reverting is not this service's job.
* **Section 6.1** (page 5) - ``Cancelled`` means a new start is not possible and
  open attempts become ``Cancelled``. That sentence is the whole of the
  cancellation contract.
* **Section 6.2** (page 5) - the attempt lifecycle contains exactly two
  cancellation edges, ``Not Started -> Cancelled`` and ``In Progress ->
  Cancelled``, both "by HR cancelling the exam". ``Submitted``, ``Timed Out``,
  ``Interrupted``, and ``Cancelled`` are terminal and are not moved.

No cancellation event is recorded
---------------------------------
Issue #154 asked for a cancellation event per transitioned attempt. PRD
section 8 lists eleven attempt event types; none represents cancellation. The
approved application contract contains twelve values, including ``TabVisible``,
added through Issue #18. This service does not add or repurpose an event type.
Cancellation is represented by the persisted exam and attempt statuses.

What this service deliberately does not do
------------------------------------------
* It does not delete or rewrite answers. ``CandidateAnswer`` rows are neither
  read nor written here; section 10 / NFR-09 owns their eventual deletion.
* It does not delete recording metadata. Active sources are closed through the
  existing ``finalize_attempt_recordings`` helper so no source keeps recording
  against a cancelled attempt, and the rows themselves stay.
* It does not cancel invitations. ``app.services.invitation_validation`` already
  treats a ``Cancelled`` exam as authoritative for every one of its invitations
  and returns the ``CANCELLED`` outcome before any attempt rule is consulted, so
  an invitation-level write would add no behaviour and would rewrite rows the
  PRD does not ask this service to touch.
* It does not calculate, adjust, or clear an official score.
* It does not authorize. The caller decides who may cancel; this module is given
  an exam id and acts on it.
* It does not own the transaction. It flushes and returns; the caller commits or
  rolls back.

Terminal attempts are preserved
-------------------------------
Only ``Not Started`` and ``In Progress`` are moved. The set is named
``CANCELLABLE_ATTEMPT_STATUSES`` and is deliberately not
``invitation_validation.TERMINAL_ATTEMPT_STATUSES`` or
``exam_update.ENTRY_PROVING_STATUSES``: those two answer different questions
("is this attempt finished?" and "was this exam ever started?"), and neither is
the question this service asks. Reusing either would conflate three predicates
the PRD treats separately, which is why this module states its own pair.

Idempotence and the exam statuses
---------------------------------
A second cancellation request on an already-``Cancelled`` exam is a no-op
success: the exam is returned unchanged, no attempt is locked, and nothing is
flushed. Issue #154 requires repeated cancellation to be safe and to leave
previously terminal attempts alone, and a no-op is the only behaviour that
satisfies both without inventing a state change that did not happen.

``Created`` and ``Published`` are the only statuses that may be *newly*
cancelled. There is no third ineligible status to report: ``ExamStatus`` has
three members, so anything that is neither cancellable nor already ``Cancelled``
is unrepresentable, and the service has no "unsupported status" branch. An
impossible stored value is left to fail loudly at read time as a hard model
error rather than being silently cancelled.

``publish_exam`` reaches the opposite conclusion about a repeat and rejects it.
The two are deliberately asymmetric. Section 5.1 step 7 makes publication
repeatable over an exam's life, so a repeat publish asks to move a state that is
not the source state; a repeat cancel asks for a state the exam is already in.
The asymmetry is recorded here so it reads as a decision rather than an
oversight.

Concurrency and lock order
--------------------------
The approved order is ``exam -> invitation -> attempt``
(``app.services.assessment_startup_orchestration``). This service locks the exam
row ``FOR UPDATE`` first, then attempts in ascending ``id`` order, and locks no
invitation row. That is a subsequence of the approved order, so it cannot
deadlock against a transaction that follows the order in full.

Each attempt is locked and then **re-read**, because a row returned by
``FOR UPDATE`` is only as fresh as the instant the lock was granted: an attempt
that was ``In Progress`` when the statement was built may have become
``Timed Out`` or ``Interrupted`` while this transaction waited. Re-reading the
locked row before choosing to write is what stops cancellation from overwriting
a concurrent terminal transition.

On SQLite ``FOR UPDATE`` is a no-op, so the SQLite suite verifies behaviour, not
the PostgreSQL guarantee. **No test in this repository demonstrates the
serialization against a real server**, and none is claimed: there is no
``test_exam_cancellation_postgres.py``. The suite asserts that the statements are
built in the locking form, that the lock order is the approved subsequence, and
that the re-read after locking decides the write. Those are the three things the
argument rests on; the contention itself is unobserved here.

Recording finalization and partial state
----------------------------------------
An attempt being cancelled may still have a webcam or screen source recording.
``finalize_attempt_recordings`` completes those sources, and raises
``InconsistentRecordingFinalizationStateError`` for a source left in ``Pending``
or ``Starting``. That is a contract violation rather than a normal cancellation,
so it is not swallowed: it is reported as
``ExamCancellationRecordingFinalizationError``, and the cancellation is undone.

Undoing it without spending the caller's work
---------------------------------------------
The write half of this service runs inside a SAVEPOINT, and a failure there
rolls back **only** that savepoint. ``db.rollback()`` was the obvious way to
discard a half-applied cancellation and it is the wrong one: it discards the
caller's entire transaction, including unrelated work the service never saw. A
caller that had a pending change of its own would lose it because a recording
source happened to be in ``Pending``.

That guarantee is real, but it is **not unconditional**, and the three failure
points do not behave the same way. They are separated here because a caller that
catches an exception from this service needs to know which one it is in before
it decides whether to commit.

1. **After ``begin_nested()`` has opened the savepoint.** This covers every
   failure inside the attempt loop, the recording finalization, and the final
   flush. The savepoint is rolled back and nothing else: the caller's
   transaction is still usable, its unrelated pending work is still there, and
   the caller can commit. The savepoint rollback also restores the in-memory ORM
   state, so an attempt this service had already marked ``Cancelled`` reads as
   its original status again and a later commit writes the pre-cancellation
   statuses rather than a partial cancellation.

2. **During ``begin_nested()``'s own pre-flush.** ``Session.begin_nested()``
   flushes pre-existing pending state before it opens the savepoint. If that
   flush fails, the savepoint never opened, so there is nothing for this service
   to roll back, and SQLAlchemy leaves the session in a failed state: the
   transaction is still present, but every subsequent statement and the commit
   itself raise ``PendingRollbackError`` until the caller rolls back. The
   exception the caller sees is its own invalid work surfacing, not a
   cancellation failure. **The caller must roll back before reusing the
   session.** It cannot commit its way out of this one.

3. **During the exam lock read, before the savepoint.** ``_load_exam_for_update``
   is a query, so it triggers autoflush, and a caller with invalid pending work
   can fail here instead of at step 2 with the same consequence: no savepoint
   exists to roll back and the session is left failed. A genuine database error
   at this read -- a lost connection, a lock timeout -- also leaves the
   transaction in whatever state the driver put it in, which this service does
   not attempt to repair. **Transaction usability after this failure is not
   guaranteed.**

The distinction matters because only the first case is recoverable by
committing. This service deliberately does not roll back the caller's
transaction to make cases 2 and 3 uniform with case 1: doing so would destroy
the caller's work in order to tidy up a session state the caller can inspect and
recover from itself.

The savepoint is opened after the exam lock and the idempotent check and before
the first attempt is locked. The exam row lock is unaffected by a savepoint
rollback: locks are transaction-scoped, so the caller still holds the exam row
until it commits or rolls back.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.exam import Exam, ExamStatus
from app.services.recording_finalization import (
    RecordingFinalizationError,
    finalize_attempt_recordings,
)

__all__ = [
    "CANCELLABLE_ATTEMPT_STATUSES",
    "ExamCancellationError",
    "ExamCancellationNotFoundError",
    "ExamCancellationRecordingFinalizationError",
    "cancel_exam",
]

logger = logging.getLogger(__name__)


class ExamCancellationError(Exception):
    """Base class for every failure the exam cancellation service reports."""


class ExamCancellationNotFoundError(ExamCancellationError):
    """The requested exam does not exist."""


class ExamCancellationRecordingFinalizationError(ExamCancellationError):
    """A cancelled attempt's recording sources could not be closed.

    ``finalize_attempt_recordings`` raises its own
    ``InconsistentRecordingFinalizationStateError``. This class exists so a
    caller can catch the cancellation-shaped failure without importing the
    recording module. The original message is preserved because it names the
    attempt id and the source status, which is operational data rather than
    assessment content, and the caller needs it to act.
    """

    def __init__(self, message: str, *, attempt_id: int) -> None:
        super().__init__(message)
        self.attempt_id = attempt_id


#: The only two attempt statuses cancellation moves. Section 6.2 (page 5) gives
#: exactly these two edges into ``Cancelled``; every other attempt status is
#: terminal and is preserved untouched.
CANCELLABLE_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
    }
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _load_exam_for_update(db: Session, exam_id: int) -> Exam | None:
    """Select the exam row and lock it for the rest of the transaction.

    ``FOR UPDATE`` is a no-op on SQLite, which the SQLite suite runs on, so the
    suite cannot observe the lock doing anything. On PostgreSQL the clause is
    what is expected to serialize concurrent cancellations of the same exam and to
    serialize this transaction against ``update_exam`` and ``publish_exam``, which
    lock the same row first. That is the design, not a measured result: no test in
    this repository runs against a real server, so the serialization is argued
    from the locking form of the statement and the lock order, not demonstrated.

    ``populate_existing`` is required, not optional, and for the same reason the
    other locking services in this package use it: the caller may already have
    loaded this exam, and without it SQLAlchemy returns the identity-map copy
    with its stale attributes. The row would be locked while the status this
    service decides on came from before the lock, so a cancellation committed by
    another transaction would be invisible and the idempotent no-op would be
    missed.
    """

    return db.scalars(
        select(Exam)
        .where(Exam.id == exam_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt | None:
    """Lock one attempt row and return it as committed at lock time.

    The read happens after the lock is granted, so the returned status is the
    one a concurrent writer committed, not the one this transaction saw when it
    built its candidate list. That ordering is the point: it is what keeps
    cancellation from overwriting a terminal transition.

    ``populate_existing`` is what makes that true rather than merely intended.
    Without it SQLAlchemy hands back the identity-map copy, so an attempt the
    caller had already loaded would be re-read as its pre-lock status even though
    the row is now locked -- and a ``Timed Out`` attempt committed while this
    transaction waited would be overwritten with ``Cancelled``. The lock would
    protect a row nobody re-read.
    """

    return db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def _open_attempt_ids(db: Session, exam_id: int) -> list[int]:
    """Return this exam's open attempt ids in deterministic ascending order.

    An advisory pre-read only: it decides which rows are worth locking. The
    status is re-read under the lock before anything is written, so a stale
    result here can cost an extra lock and never an extra write.
    """

    return list(
        db.scalars(
            select(AssessmentAttempt.id)
            .where(AssessmentAttempt.exam_id == exam_id)
            .where(AssessmentAttempt.status.in_(list(CANCELLABLE_ATTEMPT_STATUSES)))
            .order_by(AssessmentAttempt.id.asc())
        ).all()
    )


def _finalize_recordings(db: Session, attempt_id: int, now: datetime) -> None:
    """Close this attempt's active recording sources, or report the failure.

    The instant is injected rather than re-read so the attempt's
    ``completed_at`` and every source's ``ended_at`` are the same moment.

    Only the recording module's own failures are translated. ``SQLAlchemyError``
    and any programming error propagate unchanged: a database failure is a
    database failure, and reporting it as a recording-finalization problem would
    send the caller looking in the wrong place. ``RecordingFinalizationError`` is
    the base class, so the inconsistency it raises is caught here while every
    unrelated exception is not.
    """

    try:
        finalize_attempt_recordings(db, attempt_id, now_fn=lambda: now)
    except RecordingFinalizationError as error:
        raise ExamCancellationRecordingFinalizationError(
            str(error), attempt_id=attempt_id
        ) from error


def cancel_exam(
    db: Session,
    *,
    exam_id: int,
    now_fn: Callable[[], datetime] | None = None,
) -> Exam:
    """Cancel one exam and every attempt on it that is still open.

    The caller owns the transaction: this function flushes but never commits, so
    the caller decides whether the cancellation is kept, and a caller that rolls
    back discards the exam status, the attempt statuses, and the closed recording
    sources as one unit.

    The order of operations is the contract:

    1. Lock the exam row ``FOR UPDATE``.
    2. Reject a missing exam.
    3. Return an already-``Cancelled`` exam unchanged: repeated cancellation is a
       no-op success.
    4. Walk this exam's open attempts in ascending ``id`` order. For each, lock
       the row and re-read its status; skip it unless it is still ``Not Started``
       or ``In Progress`` at lock time.
    5. Set ``status`` to ``Cancelled`` and stamp ``completed_at``.
    6. Close the attempt's active recording sources through
       ``finalize_attempt_recordings``.
    7. Set the exam's ``status`` to ``Cancelled`` and flush.

    Steps 4 to 7 run inside a SAVEPOINT opened after step 3, so a failure there
    undoes the cancellation and leaves the caller's transaction usable. Steps 1
    to 3 stay outside it: they are reads and the idempotent return, and a
    savepoint opened before the exam lock would flush the caller's pending work
    for a call that may turn out to be a no-op.

    The three failure points are **not** equally recoverable, and the module
    docstring sets them out in full. In short: a failure raised from inside the
    savepoint leaves the caller able to commit; a failure in the savepoint's
    pre-flush, or in the exam lock read before the savepoint exists, leaves the
    session failed and the caller must roll back before reusing it.

    No step commits. Flushes happen inside the loop because recording
    finalization flushes its own source updates, and again at the end for the
    exam and attempt statuses, but a flush is not a commit: until the caller
    commits, every one of those writes is still discardable.

    Args:
        db: Caller-owned session. Not committed by this function.
        exam_id: Persistent identifier of the exam to cancel.
        now_fn: Injectable server-side UTC clock, for deterministic tests. The
            instant is read once, after the exam lock, and serves every
            ``completed_at`` and ``ended_at`` written by this call.

    Returns:
        The cancelled, flushed ``Exam``. When the exam was already ``Cancelled``
        it is returned unchanged and nothing is flushed.

    Raises:
        ExamCancellationNotFoundError: No exam has that id. Nothing was mutated,
            so the session is left exactly as the caller had it.
        ExamCancellationRecordingFinalizationError: A cancelled attempt has a
            recording source in ``Pending`` or ``Starting``. Raised from inside
            the savepoint, so the savepoint is rolled back before the error
            propagates and no partial cancellation can be committed by a caller
            that catches it.
        SQLAlchemyError: A database failure at the exam lock read, an attempt
            lock read, the recording finalization, or the flush, re-raised
            unchanged. Where it was raised decides what the caller can do next:
            from inside the savepoint the caller may still commit, while from
            the pre-flush or the exam lock read the session is failed and the
            caller must roll back first.

    A caller that catches a failure raised from inside the savepoint may commit
    and keep everything that was not part of the cancellation. A caller that
    catches a failure raised before the savepoint exists must roll back before
    reusing the session; it cannot commit. The module docstring explains why the
    two are different.
    """

    clock = now_fn or _utc_now

    # Step 1 and step 2: the exam lock, and the refusal for a missing exam.
    # Both are outside the savepoint. The lock is transaction-scoped either way,
    # and a refusal raised before any mutation has nothing to discard, so there
    # is no reason to involve the caller's transaction.
    exam = _load_exam_for_update(db, exam_id)
    if exam is None:
        logger.info("exam_cancel_rejected exam_id=%s reason=exam_not_found", exam_id)
        raise ExamCancellationNotFoundError(f"Exam {exam_id} does not exist")

    # Step 3: repeated cancellation is a no-op success. No savepoint is opened
    # either, because nothing will be written, and opening one would flush the
    # caller's pending work for a call that changes nothing.
    if exam.status is ExamStatus.CANCELLED:
        logger.info("exam_cancel_noop exam_id=%s reason=already_cancelled", exam_id)
        return exam

    # Read the clock once, after the exam lock, and use that one instant for
    # every attempt stamp and every recording end. A reading taken before the
    # lock could be stale by the length of the wait.
    now = clock()

    # Steps 4 to 7 run in a savepoint so a failure undoes the cancellation and
    # nothing else. ``begin_nested()`` flushes the caller's pre-existing pending
    # state first, which is what puts that work outside the rollback boundary.
    #
    # That pre-flush is the one failure this service cannot clean up after. The
    # savepoint has not opened, so there is nothing to roll back, and SQLAlchemy
    # leaves the session failed: the caller must roll back before reusing it and
    # cannot commit past this. The exception is the caller's own invalid work
    # surfacing, and it propagates from here before this service has written
    # anything. See the module docstring for all three failure points.
    savepoint = db.begin_nested()
    try:
        cancelled_attempt_ids: list[int] = []
        for attempt_id in _open_attempt_ids(db, exam_id):
            attempt = _lock_attempt(db, attempt_id)
            if attempt is None:
                # The row disappeared between the advisory read and this lock.
                continue

            # Re-read under the lock. A concurrent timeout or interruption may
            # have made this attempt terminal while this transaction waited, and
            # a terminal attempt is preserved rather than overwritten.
            if attempt.status not in CANCELLABLE_ATTEMPT_STATUSES:
                continue

            attempt.status = AttemptStatus.CANCELLED
            attempt.completed_at = now
            cancelled_attempt_ids.append(attempt_id)

            # Close this attempt's sources in the same unit of work, so no
            # source keeps recording against a cancelled attempt and so a
            # rollback discards both halves together.
            _finalize_recordings(db, attempt_id, now)

        exam.status = ExamStatus.CANCELLED
        db.flush()

    except BaseException as error:
        # Roll the savepoint back and nothing more. This is what keeps the
        # cancellation all-or-nothing without spending the caller's unrelated
        # work: earlier attempts in the loop may already carry ``Cancelled``,
        # and the savepoint discard is what stops a caller that catches this and
        # commits from persisting a partial cancellation. The in-memory ORM
        # state is restored with it, so the caller's later commit writes the
        # pre-cancellation statuses.
        #
        # ``BaseException`` rather than ``Exception``: a ``KeyboardInterrupt`` or
        # other interruption in the middle of the loop would otherwise leave the
        # savepoint open and half the cancellation staged. It is re-raised
        # unchanged, so nothing is swallowed; only the discard is guaranteed.
        savepoint.rollback()
        reason = (
            "recording_finalization"
            if isinstance(error, ExamCancellationRecordingFinalizationError)
            else "database_error"
        )
        logger.warning("exam_cancel_failed exam_id=%s reason=%s", exam_id, reason)
        raise

    logger.info(
        "exam_cancelled exam_id=%s attempts_cancelled=%d",
        exam_id,
        len(cancelled_attempt_ids),
    )
    return exam