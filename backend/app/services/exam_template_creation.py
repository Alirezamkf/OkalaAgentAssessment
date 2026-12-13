"""Create one reusable ExamTemplate (template management API).

An ``ExamTemplate`` is the reusable source of question content. This service
creates the template record and nothing else: it writes no
``ExamTemplateQuestion``, no ``ExamTemplateQuestionOption``, and no Candidate
Snapshot row. A new template therefore starts with an empty question bank, which
is the correct starting state for the authoring endpoints in
``app.api.v1.exam_template_questions``.

PRD position
------------
The approved PRD does not describe a reusable template as a product concept;
templates are the architectural layer from Issues #12/#13, confirmed as the
reusable question source by Issue #338. The PRD therefore supplies no
template-level field rules, and this service invents none. It enforces only what
the existing ``exam_templates`` columns already require: a non-empty name that
fits ``String(200)``, and an optional free-text description.

There is deliberately no uniqueness rule on ``name``. The ``exam_templates``
table declares no unique constraint on it, unlike ``exams.name``, and adding one
here would be a product decision the PRD and the schema do not make. Two
templates may therefore share a name, and a caller that wants distinct names must
enforce that itself.

Creator identity
----------------
``created_by_hr_user_id`` comes from ``actor.hr_user.id``, which the session
dependency resolved from persisted server-side state. It is never read from the
request: ``ExamTemplateCreate`` forbids extra fields, so a payload that supplies a
creator id is rejected with a 422 rather than trusted or silently ignored.

Candidate Snapshot isolation
----------------------------
Creating a template cannot create or modify a Candidate Snapshot. Snapshots are
``ExamQuestion``/``ExamQuestionOption`` rows owned by an ``ExamInvitation`` and
are written only during candidate registration (Issue #338). This service issues
no query or write against those tables.

Transaction contract
--------------------
The caller owns the transaction: this function flushes but never commits, so the
route decides whether the change is kept. On any database failure the session is
rolled back before the original exception is re-raised, so a caller cannot mistake
a failed creation for a successful one.
"""

import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.schemas.exam_template import ExamTemplateCreate, ExamTemplateResponse
from app.services.exam_template_listing import build_template_response
from app.services.exam_template_question_creation import (
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)


class ExamTemplateManagementError(Exception):
    """Base class for every failure the template management services report."""


class ExamTemplateValidationError(ExamTemplateManagementError):
    """The requested template violates a field rule."""


def create_exam_template(
    db: Session,
    actor: AuthenticatedHR,
    *,
    request: ExamTemplateCreate,
) -> ExamTemplateResponse:
    """Create one template owned by the authenticated HR actor.

    The caller owns the transaction: this function flushes but never commits.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        request: A validated template creation payload.

    Returns:
        The persisted template as the HR response schema. ``question_count`` is
        counted from the database rather than assumed to be zero, so the response
        is built by the same code path as every other template response.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ExamTemplateValidationError: The payload violates a field rule.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any write, so an unauthorized caller cannot
    # create a template even with a well-formed payload.
    require_template_management_access(actor)

    name = (request.name or "").strip()
    if not name:
        # The schema rejects a blank name too, but a service must not assume its
        # caller validated anything. The database check constraint only requires
        # ``length(name) >= 1``, which a single space satisfies, so this is the
        # check that makes "not blank" true rather than "not empty".
        raise ExamTemplateValidationError("Template name must not be blank")

    description = request.description
    if description is not None:
        description = description.strip() or None

    try:
        template = ExamTemplate(
            name=name,
            description=description,
            # The creator is the authenticated actor, never a payload field.
            created_by_hr_user_id=actor.hr_user.id,
        )
        db.add(template)
        db.flush()
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding a half-created template. The log line
        # carries a fixed reason only: no SQL, no bound parameters, no driver
        # message.
        db.rollback()
        logger.warning(
            "exam_template_creation_failed created_by_hr_user_id=%s "
            "reason=database_error",
            actor.hr_user.id,
        )
        raise

    logger.info(
        "exam_template_created template_id=%s created_by_hr_user_id=%s",
        template.id,
        template.created_by_hr_user_id,
    )
    return build_template_response(db, template)
