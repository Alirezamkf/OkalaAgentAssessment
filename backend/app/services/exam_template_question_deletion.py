"""Delete one question from a reusable ExamTemplate (Issue #73).

A template question and its options are template-owned content. An actual Exam
holds independent ``ExamQuestion``/``ExamQuestionOption`` copies that have no
foreign key back to the template, so deleting template content cannot reach an
exam that was already created from it. That separation is structural, not a
convention this service has to remember: there is no row to cascade to.

PRD position
------------
The PRD describes question management for the actual exam (FR-02, page 6) and
the historical edit lock that applies to an exam's questions, answer key,
duration, and availability window once its first attempt enters ``In Progress``
(FR-01, section 7.1, page 6). It says nothing about deleting a question from a
reusable template, and a template has no attempts, so no lock is applied here.
Applying the exam lock to template content would invent a restriction the PRD
does not state.

The PRD also defines no template-level deletion or archival policy. Issue #73
mentions one, but that is a different operation from deleting a question inside
a template, so it is deliberately out of scope: this module deletes a question,
never an ``ExamTemplate``, and it changes no foreign key, migration, or ORM
relationship.

Authorization
-------------
``require_template_management_access`` from the creation service is reused
rather than reimplemented. It admits every persisted HR role (``HR``,
``HRAdmin``, ``HRManagement``), matching the PRD role table on page 3, and it
fails closed: an identity whose role cannot be resolved to a real ``HRRole`` is
refused instead of being treated as authorized by default. Technical Support is
not an ``HRRole`` member and cannot reach this service through the HR
authentication dependency.

The check runs before any database read, so an unauthorized caller learns
nothing about which templates or questions exist.

Transaction
-----------
The caller owns the transaction. This service flushes and never commits, so a
caller can compose the deletion with other work and decide the boundary. On any
database failure the session is rolled back and the original exception is
re-raised unchanged: a deletion that could not complete must not look like a
success, and the caller must not inherit a session holding a half-applied
delete.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.services.exam_template_question_creation import (
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
    require_template_management_access,
)
from app.services.exam_template_question_update import (
    ExamTemplateQuestionNotFoundError,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)


def _load_question_for_delete(
    db: Session,
    *,
    exam_template_id: int,
    question_id: int,
) -> ExamTemplateQuestion | None:
    """Load one question scoped to its template, locking the row.

    The lookup is scoped by template id, so a question belonging to another
    template is simply not found. That is deliberate: reporting "this question
    exists, but not in your template" would disclose another template's content.

    ``FOR UPDATE`` serializes concurrent writes to the same question on
    PostgreSQL. SQLite ignores the clause, so the SQLite tests verify behaviour
    rather than that guarantee.
    """

    return db.scalars(
        select(ExamTemplateQuestion)
        .where(ExamTemplateQuestion.id == question_id)
        .where(ExamTemplateQuestion.exam_template_id == exam_template_id)
        .with_for_update()
    ).first()


def delete_template_question(
    db: Session,
    actor: AuthenticatedHR,
    *,
    exam_template_id: int,
    question_id: int,
) -> None:
    """Delete one template question and its options.

    The caller owns the transaction: this function flushes but never commits.

    The options are removed through the ORM relationship, which is configured
    ``cascade="all, delete-orphan"``, so they are deleted with their parent in
    one unit of work and no option row can be left pointing at a question that
    no longer exists. The database also declares ``ON DELETE CASCADE`` on
    ``exam_template_question_options.exam_template_question_id``, but this
    service does not rely on that alone: the ORM cascade emits the deletes
    explicitly, so the outcome does not depend on the database enforcing a
    foreign-key action.

    Nothing here touches an actual Exam. There is no query against ``exams``,
    ``exam_questions``, or ``exam_question_options``, and no propagation step,
    because an exam's content is an independent copy with no reference to the
    template row being deleted.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        exam_template_id: The template that must own the question.
        question_id: Persistent identifier of the question to delete.

    Returns:
        None. A successful return means the question and its options are gone
        from the session's view and the delete is flushed.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage template content.
        ExamTemplateNotFoundError: No template has that id.
        ExamTemplateQuestionNotFoundError: No question has that id in that
            template, including a question that belongs to another template.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any read, so an unauthorized caller learns
    # nothing about which templates or questions exist.
    require_template_management_access(actor)

    try:
        template = db.get(ExamTemplate, exam_template_id)
        if template is None:
            raise ExamTemplateNotFoundError(
                f"Exam template {exam_template_id} does not exist"
            )

        question = _load_question_for_delete(
            db, exam_template_id=exam_template_id, question_id=question_id
        )
        if question is None:
            raise ExamTemplateQuestionNotFoundError(
                f"Question {question_id} does not exist in template {exam_template_id}"
            )

        # Clearing the collection first makes the option deletes explicit and
        # keeps them in the same unit of work as the parent delete, so the two
        # cannot diverge.
        question.options = []
        db.delete(question)
        db.flush()
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding a half-deleted question. The log line
        # carries ids and a fixed reason only: no SQL, no bound parameters, no
        # driver message.
        db.rollback()
        logger.warning(
            "exam_template_question_delete_failed template_id=%s question_id=%s "
            "reason=database_error",
            exam_template_id,
            question_id,
        )
        raise

    logger.info(
        "exam_template_question_deleted template_id=%s question_id=%s",
        exam_template_id,
        question_id,
    )
