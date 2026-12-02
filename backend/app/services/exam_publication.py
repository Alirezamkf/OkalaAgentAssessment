"""Exam publication service (Issue #76).

This module owns the one lifecycle write that publishes an actual exam. Like
every other service in ``app/services/``, it does not own the transaction: it
flushes and returns the ORM object, and the API route commits after it returns
successfully. Issue #77 is the route.

The governing PRD rules
-----------------------
* **FR-08** (page 7, section 7.1) — publication is possible only when the exam
  has at least one complete question, exactly one correct option per question, a
  positive score, a duration between 20 and 25 minutes, and a valid link window
  whose end is after its start. When validation fails the status remains
  ``Created``. That sentence is the whole of the failure contract: a failed
  publication is not a partial publication and not a status change.
* **Section 5.1 step 7** (page 4) — HR publishes the exam, and may revert the
  publication while no attempt has started. Reverting is explicitly *not* this
  service's job; it is named here only because it is what makes
  ``Created -> Published`` a repeatable transition over an exam's life rather
  than a once-only one.
* **Section 6.1** (page 5) — ``Published`` means the exam is published and a
  start is possible only inside the link window after the section 5.2 controls.
  ``Cancelled`` means a new start is not possible and open attempts become
  ``Cancelled``.

What this service deliberately does not do
------------------------------------------
* It does not validate. Every content and configuration rule lives in
  ``app.services.exam_publication_validation`` (Issue #75) and is reused here
  unchanged. Duplicating a single rule would create two sources of truth that
  can drift, so this module imports the validator and never restates it.
* It does not copy questions or options. An actual exam's ``ExamQuestion`` and
  ``ExamQuestionOption`` rows are its own snapshot, created when the exam was
  created from a template. Publication reads that snapshot and nothing else.
* It does not read, write, or lock ``ExamTemplate`` rows. A template edit after
  exam creation cannot reach an exam, and publication must not be able to
  either.
* It does not create invitations, candidate registrations, or assessment
  attempts. Section 5.1 step 5 has HR create candidate links, and Issue #76's
  acceptance criteria state publication has no such side effect.
* It does not select invitation-specific questions. That is a later step built
  from the exam's own snapshot.

Eligible lifecycle state
------------------------
Only ``Created`` may be published. The reasoning, and the one genuine PRD
ambiguity this issue has to resolve, is recorded in ``publish_exam`` and in the
module-level note on repeat publication below.

Repeat publication
------------------
The approved PRD defines three exam statuses and exactly one publication
transition, ``Created -> Published``. It never states what a second publication
request on an already-``Published`` exam should do. Issue #76 says "change Exam
status from Created to Published", which describes that transition and no other.

Two behaviours are defensible and the PRD chooses neither:

* treat the repeat as an idempotent success, or
* reject it as an ineligible state.

This module rejects it. An idempotent success would report a state change that
did not happen, and the PRD gives no basis for claiming one. Rejecting invents
no transition: it declines to perform one the approved document does not
describe. The choice is surfaced to the caller as a distinct, catchable error so
Issue #77 can map it to whatever response the product owner settles on. If the
product owner later decides publication should be idempotent, that is a one-line
change here and a documented product decision, not a silent default.

Concurrency
-----------
The exam row is selected ``FOR UPDATE`` before the state check, the validation
read, and the write. On PostgreSQL a concurrent publication of the same exam
therefore serializes behind this one: the second transaction blocks on the row
lock, then re-reads the committed ``Published`` status and is rejected as
ineligible instead of publishing twice. SQLite ignores ``FOR UPDATE``, so the
SQLite suite verifies behaviour, not this guarantee; the PostgreSQL test is what
demonstrates it.

The lock is taken on the exam row alone. That is sufficient because publication
writes only ``exams.status``: the question and option snapshot rows are read,
never written, so no concurrent writer of those rows can interleave a change
that this transaction would miss. A concurrent question edit is the one case
worth naming, and it is already excluded by FR-01, which locks question content
once the first attempt enters ``In Progress``; before that point a concurrent
edit either commits before this transaction reads (and is validated) or blocks
on its own path. Publication additionally requires ``Created``, and an exam with
an attempt in progress is not in ``Created``.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus
from app.services.exam_publication_validation import (
    ExamPublicationValidation,
    validate_exam_for_publication,
)

logger = logging.getLogger(__name__)

__all__ = [
    "ExamPublishError",
    "ExamPublishIneligibleStateError",
    "ExamPublishNotFoundError",
    "ExamPublishValidationFailedError",
    "publish_exam",
]


class ExamPublishError(Exception):
    """Base class for every failure the exam publication service reports."""


class ExamPublishNotFoundError(ExamPublishError):
    """The requested exam does not exist.

    Deliberately a distinct class from
    ``exam_publication_validation.ExamPublicationNotFoundError``. The two are
    raised by different layers and a caller may need to catch one without the
    other; sharing a class would make that impossible and would also make a
    missing exam indistinguishable from a validator-level miss.
    """


class ExamPublishIneligibleStateError(ExamPublishError):
    """The exam is not in ``Created``, so ``Created -> Published`` cannot run.

    Carries the status that was found, so a caller can report it without a
    second read. The value is one of the three PRD statuses and is not sensitive.
    """

    def __init__(self, message: str, *, current_status: ExamStatus) -> None:
        super().__init__(message)
        self.current_status = current_status


class ExamPublishValidationFailedError(ExamPublishError):
    """FR-08 validation failed, so the exam stays in ``Created``.

    The complete validation result is attached rather than flattened into the
    message. FR-08 requires the errors to be shown to HR, and HR needs the whole
    list to fix the exam in one pass, so the caller must receive every violation
    with its stable code and the offending question id.
    """

    def __init__(self, message: str, *, validation: ExamPublicationValidation) -> None:
        super().__init__(message)
        self.validation = validation


def _load_exam_for_update(db: Session, exam_id: int) -> Exam | None:
    """Select the exam row and lock it for the duration of the transaction.

    ``FOR UPDATE`` is a no-op on SQLite, which the SQLite suite runs on; on
    PostgreSQL it serializes concurrent publications of the same exam. This
    mirrors ``app.services.exam_update._load_exam_for_update`` so both writers of
    ``exams`` acquire the same lock in the same order.
    """

    return db.scalars(
        select(Exam).where(Exam.id == exam_id).with_for_update()
    ).one_or_none()


def publish_exam(db: Session, *, exam_id: int) -> Exam:
    """Publish one actual exam after validating its own content and configuration.

    The caller owns the transaction: this function flushes but never commits, so
    the route decides whether the publication is kept.

    The order of operations is the contract:

    1. Lock the exam row ``FOR UPDATE``.
    2. Reject a missing exam.
    3. Reject any status other than ``Created``.
    4. Validate the exam's own snapshot with Issue #75's validator.
    5. On any violation, raise without writing: FR-08 keeps the exam in
       ``Created``.
    6. Only then set ``status`` to ``Published`` and flush.

    Steps 4 and 6 are in that order on purpose. Validation runs before the
    mutation, so a rejected publication leaves the ORM object untouched as well
    as the database, and no caller can observe a half-published exam.

    Args:
        db: Caller-owned session. Not committed by this function.
        exam_id: Persistent identifier of the exam to publish.

    Returns:
        The published, flushed ``Exam`` with ``status`` set to ``Published``.

    Raises:
        ExamPublishNotFoundError: No exam has that id.
        ExamPublishIneligibleStateError: The exam is ``Published`` or
            ``Cancelled``. See the module note on repeat publication.
        ExamPublishValidationFailedError: FR-08 validation failed; the exam is
            unchanged and still ``Created``.
        SQLAlchemyError: A database failure at the row-lock read, the validation
            read, or the flush, after the session is rolled back. The original
            exception is re-raised unchanged.
    """

    # Every database operation sits inside one handler: the row-lock read, the
    # validation read, and the flush. A failure at any of them leaves the session
    # in a failed transaction, so all three need the same rollback-and-re-raise
    # treatment. Domain errors raised in here are not ``SQLAlchemyError``, so
    # they pass through untouched.
    try:
        exam = _load_exam_for_update(db, exam_id)
        if exam is None:
            logger.info("exam_publish_rejected exam_id=%s reason=exam_not_found", exam_id)
            raise ExamPublishNotFoundError(f"Exam {exam_id} does not exist")

        # Only ``Created`` may be published. The PRD defines one publication
        # transition and no other, so ``Published`` (already published) and
        # ``Cancelled`` (a new start is not possible, section 6.1) are both
        # rejected rather than silently accepted or silently republished.
        if exam.status is not ExamStatus.CREATED:
            logger.info(
                "exam_publish_rejected exam_id=%s reason=ineligible_status status=%s",
                exam_id,
                exam.status.value,
            )
            raise ExamPublishIneligibleStateError(
                f"Exam {exam_id} is {exam.status.value} and cannot be published",
                current_status=exam.status,
            )

        # Issue #75 owns every rule. This call is read-only: it never flushes,
        # commits, or rolls back, and it reads the exam's own question snapshot
        # rather than any template row.
        validation = validate_exam_for_publication(db, exam_id=exam_id)

        if not validation.is_publishable:
            # Log the codes only. Question text, option text, and scores are
            # content and must not reach a log line (NFR-08).
            logger.info(
                "exam_publish_rejected exam_id=%s reason=validation_failed "
                "violation_count=%s codes=%s",
                exam_id,
                len(validation.violations),
                ",".join(sorted({violation.code.value for violation in validation.violations})),
            )
            raise ExamPublishValidationFailedError(
                f"Exam {exam_id} failed publication validation",
                validation=validation,
            )

        exam.status = ExamStatus.PUBLISHED
        db.flush()
    except SQLAlchemyError:
        # The caller must not treat the session as holding a partially applied
        # publication, so the failed unit of work is discarded before re-raising.
        # The log line carries the exam id and a fixed reason only: no SQL, no
        # bound parameters, no driver message.
        db.rollback()
        logger.warning("exam_publish_failed exam_id=%s reason=database_error", exam_id)
        raise

    logger.info("exam_published exam_id=%s", exam_id)
    return exam
