"""Delete one reusable ExamTemplate, refusing while an Exam still references it.

Deletion policy
---------------
This service implements a **physical delete that is refused while any Exam still
references the template**. It introduces no archive column and no migration.

Why physical deletion is safe
-----------------------------
A template owns its questions and options, and nothing else owns the template.
``exam_template_questions.exam_template_id`` and
``exam_template_question_options.exam_template_question_id`` both declare
``ON DELETE CASCADE``, and the ORM relationships are ``cascade="all,
delete-orphan"``, so a template's question bank is removed with it in one unit of
work and no option row can be left pointing at a question that no longer exists.

Critically, deletion cannot reach candidate evidence. Under Issue #338 a Candidate
Snapshot is an invitation-owned ``ExamQuestion``/``ExamQuestionOption`` row holding
its own copy of the selected question text, score, options, and answer key. Those
rows have no foreign key to ``exam_templates``, ``exam_template_questions``, or
``exam_template_question_options``, so deleting a template and its questions
leaves every existing snapshot, attempt, answer, and score untouched. That
separation is structural: there is no row to cascade to.

Why an Exam reference blocks the delete
---------------------------------------
``exams.exam_template_id`` is a real foreign key to ``exam_templates.id`` with no
``ON DELETE`` action, so the database itself would reject the delete with an
integrity error. Translating that into a clear domain error is better than
surfacing a 500, but the dependency is also a product one, not just a constraint:

* ``app.services.exam_publication_validation`` requires an exam's source template
  to exist and reports ``TEMPLATE_NOT_FOUND`` otherwise, so deleting the template
  would make a ``Created`` exam permanently unpublishable;
* ``app.services.candidate_registration`` loads the exam's template and its
  questions to build each invitation's snapshot, so deleting the template would
  make it impossible to invite any further candidate to that exam.

An exam that already has invitations keeps its snapshots and remains fully
functional, but the exam can never gain another invitation. Refusing the delete
keeps that from happening silently. The caller's remedy is to remove or reassign
the dependent exams first, which is a decision this service does not make for
them.

Why not an archive flag
-----------------------
The approved PRD defines no template archival policy, and Issue #338 mentions
archiving only to require that it must not alter existing snapshots, not to
require that a mechanism exist. Adding an ``archived_at`` column would mean a
migration plus a filter on every existing template read, to solve a problem the
reference check already solves: a template with no exams can simply be deleted,
and a template with exams must be kept. No archive field is added.

PRD position
------------
The PRD describes question management for an actual exam (FR-02, page 6) and the
FR-01 edit lock that applies to an exam once its first attempt enters ``In
Progress``. It says nothing about deleting a reusable template, and a template has
no attempts, so no attempt-based lock is applied here. The only restriction is the
referential one described above.

Authorization
-------------
``require_template_management_access`` is reused rather than reimplemented. It
admits every persisted HR role (``HR``, ``HRAdmin``, ``HRManagement``), matching
the PRD role table on page 3, and fails closed for an identity whose role cannot
be resolved. Technical Support is not an ``HRRole`` member and cannot reach this
service through the HR authentication dependency. The check runs before any
database read, so an unauthorized caller learns nothing about which templates
exist.

Transaction contract
--------------------
The caller owns the transaction: this function flushes but never commits. On a
database failure the session is rolled back and the original exception is
re-raised unchanged, so a deletion that could not complete never looks like a
success and the caller never inherits a session holding a half-applied delete.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam import Exam
from app.models.exam_template import ExamTemplate
from app.services.exam_template_question_creation import (
    ExamTemplateNotFoundError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)


class ExamTemplateDeletionError(Exception):
    """Base class for every failure this deletion service reports."""


class ExamTemplateInUseError(ExamTemplateDeletionError):
    """An Exam still references the template, so it cannot be deleted.

    The error deliberately carries no exam ids or count. A caller learns that the
    template is still in use, which is enough to act on, and nothing about which
    exams exist or how many there are.
    """


def delete_exam_template(
    db: Session,
    actor: AuthenticatedHR,
    *,
    template_id: int,
) -> None:
    """Delete one template and its question bank, if no Exam references it.

    The caller owns the transaction: this function flushes but never commits.

    The question bank is removed through the ORM relationship, which is
    ``cascade="all, delete-orphan"``, so the questions and their options are
    deleted with the template in one unit of work. The database also declares
    ``ON DELETE CASCADE`` on both foreign keys, but this service does not rely on
    that alone: the ORM cascade emits the deletes explicitly, so the outcome does
    not depend on the database enforcing a foreign-key action.

    Nothing here touches an actual Exam, an invitation, or a Candidate Snapshot.
    The ``exams`` table is read once to decide whether deletion is allowed, and no
    row in it is written.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        template_id: The template to delete.

    Returns:
        None. A successful return means the template and its question bank are
        gone from the session's view and the delete is flushed.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ExamTemplateNotFoundError: No template has that id.
        ExamTemplateInUseError: At least one Exam still references the template.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any read, so an unauthorized caller learns
    # nothing about which template ids exist.
    require_template_management_access(actor)

    try:
        template = db.get(ExamTemplate, template_id)
        if template is None:
            raise ExamTemplateNotFoundError(
                f"Exam template {template_id} does not exist"
            )

        # ``limit(1)`` is enough: the question is whether any exam depends on this
        # template, not how many. The read is scoped to the id column so no exam
        # row or relationship is materialized.
        referencing_exam_id = db.scalar(
            select(Exam.id)
            .where(Exam.exam_template_id == template_id)
            .limit(1)
        )
        if referencing_exam_id is not None:
            raise ExamTemplateInUseError(
                f"Exam template {template_id} is still referenced by an exam"
            )

        # Clearing the collection first makes the question and option deletes
        # explicit and keeps them in the same unit of work as the parent delete,
        # so the two cannot diverge.
        template.questions = []
        db.delete(template)
        db.flush()
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding a half-deleted template. The log line
        # carries the template id and a fixed reason only: no SQL, no bound
        # parameters, no driver message.
        db.rollback()
        logger.warning(
            "exam_template_delete_failed template_id=%s reason=database_error",
            template_id,
        )
        raise

    logger.info("exam_template_deleted template_id=%s", template_id)
