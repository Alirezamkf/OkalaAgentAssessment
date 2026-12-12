"""Exam creation service.

This module owns the persistence rules for a new exam. It deliberately does not
own the transaction: following the established ``app/services/`` convention, a
service flushes and returns the ORM object, and the API route commits after the
service returns successfully. Issues #64-#66 must follow the same split.

The rules encoded here come from the approved PRD:

* FR-04 (page 6): the duration is an integer from 20 through 25 minutes and
  defaults to 25. That range and the default are enforced by
  ``ExamCreateRequest``; this service does not re-validate them.
* FR-08 (page 7): the availability window ends strictly after it starts, also
  enforced by the schema.
* FR-10 (page 7): HR supplies both ends of the availability window.
* Section 5.1.2 (page 4) and 6.1 (page 5): an exam is created in ``Created``
  status.

``Asia/Tehran`` is a display and export timezone (FR-26, DD-18), not a
persistence requirement, so the supplied offset is stored as given.

The PRD never specifies an exam name. The name constraint, its normalization,
and the ``base``/``base (2)``/``base (3)`` allocation sequence come from the
existing ``Exam`` ORM model and ``app.services.exam_name``.
"""

import logging

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus
from app.models.exam_template import ExamTemplate
from app.schemas.exam import ExamCreateRequest
from app.services.exam_name import create_exam_with_unique_name

logger = logging.getLogger(__name__)


class ExamTemplateNotFoundError(Exception):
    """The requested source template does not exist."""


def create_exam(
    db: Session,
    *,
    request: ExamCreateRequest,
    created_by_hr_user_id: int,
) -> Exam:
    """Create and flush one exam, returning the persisted ORM instance.

    The caller owns the transaction. This function flushes so that the
    database-generated primary key and every column constraint are evaluated
    before it returns, but it never commits. The route commits once the service
    has returned successfully.

    ``created_by_hr_user_id`` is required and has no default: the creator is
    resolved by the caller from the authenticated HR identity, never guessed
    here.

    On any persistence failure the session is rolled back and the original
    error propagates, so a caller cannot mistake a failed creation for a
    successful one. A rollback here discards only this unit of work; the caller
    must not treat the session as holding a partially created exam.

    Args:
        db: Caller-owned session. Not committed by this function.
        request: A validated exam creation payload.
        created_by_hr_user_id: The HR user creating the exam.

    Returns:
        The flushed ``Exam`` with its database-assigned ``id``, the final
        assigned ``name`` (which may carry a ``(2)``/``(3)`` suffix), source
        Template association, and ``Created`` status.
    """
    def exam_factory(final_name: str) -> Exam:
        return Exam(
            name=final_name,
            exam_template_id=request.exam_template_id,
            duration_minutes=request.duration_minutes,
            available_from=request.available_from,
            available_until=request.available_until,
            created_by_hr_user_id=created_by_hr_user_id,
            # Set explicitly rather than relying on the column default so the
            # in-memory object already carries the status before any refresh.
            status=ExamStatus.CREATED,
        )

    try:
        if db.get(ExamTemplate, request.exam_template_id) is None:
            raise ExamTemplateNotFoundError("Exam template does not exist")

        exam = create_exam_with_unique_name(db, request.name, exam_factory)
        # The helper flushes inside its savepoint, which is enough for the
        # constraints on ``exams``. Flushing again is a no-op when nothing is
        # pending and guarantees the caller receives a fully flushed object.
        db.flush()
    except IntegrityError:
        # Covers a foreign-key failure on created_by_hr_user_id and any other
        # integrity error the name allocator did not recognise as retryable.
        db.rollback()
        logger.warning(
            "exam_creation_failed created_by_hr_user_id=%s reason=integrity_error",
            created_by_hr_user_id,
        )
        raise
    except SQLAlchemyError:
        db.rollback()
        logger.warning(
            "exam_creation_failed created_by_hr_user_id=%s reason=database_error",
            created_by_hr_user_id,
        )
        raise

    logger.info(
        "exam_created exam_id=%s created_by_hr_user_id=%s duration_minutes=%s",
        exam.id,
        created_by_hr_user_id,
        exam.duration_minutes,
    )
    return exam
