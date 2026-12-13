"""Partially update one reusable ExamTemplate.

This service edits the template record only: its name and its description. It
never touches a question, an option, or a Candidate Snapshot.

PRD position
------------
The approved PRD does not describe a reusable template, so it states no
template-level edit lock. FR-01 (page 6, section 7.1) locks the questions, the
answer key, the duration, and the availability window of an **actual exam** once
its first attempt enters ``In Progress``. That rule is about exams, and a template
has no attempts, so applying it here would invent a restriction the PRD does not
state. The exam-level lock remains in ``app.services.exam_update``.

Ownership
---------
The PRD does not restrict template editing to the template's creator, and no
ownership rule is enforced anywhere in ``app/`` for template content (see the
module note in ``app.api.v1.exam_template_questions``). This service therefore
applies the same policy: every authorized HR role may edit any template, and
``created_by_hr_user_id`` is preserved as a record of who created it rather than
as an access rule.

That column is never written here. It is absent from ``ExamTemplateUpdate``, and
``_SYSTEM_MANAGED_FIELDS`` refuses it independently, so a hand-built payload
cannot reassign ownership through this service either.

Candidate Snapshot isolation
----------------------------
Editing a template cannot reach an existing Candidate Snapshot. Snapshots are
invitation-owned ``ExamQuestion``/``ExamQuestionOption`` rows holding copies of
the selected question text, score, options, and answer key (Issue #338). This
service issues no query or write against those tables, and a template's name and
description are not part of a snapshot at all, so an existing snapshot is
unaffected by construction rather than by a propagation step that could be
forgotten.

An existing snapshot also does not lock the template. Issue #338 requires that
editing a template after invitation creation must not alter existing snapshots;
it does not require that snapshots freeze the source template, and freezing it
would prevent HR from preparing future invitations. This service therefore
performs no snapshot or invitation lookup.

Transaction contract
--------------------
The caller owns the transaction: this function flushes but never commits. On a
database failure the session is rolled back before the original exception is
re-raised, matching the other template services. That rollback discards the
caller's whole unit of work, so a caller must not hold unrelated pending work in
the same session when it calls this service.
"""

import logging

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.schemas.exam_template import ExamTemplateResponse, ExamTemplateUpdate
from app.services.exam_template_listing import build_template_response
from app.services.exam_template_question_creation import (
    ExamTemplateNotFoundError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)

#: Columns a caller may never set through this service.
#:
#: ``created_by_hr_user_id`` is the important one: it records who created the
#: template and is not an update. ``id`` and ``created_at`` are immutable, and
#: ``updated_at`` is owned by the column's ``onupdate`` so the database clock
#: decides it rather than a client or a service. The schema already forbids all of
#: them, and this set refuses them independently for a hand-built payload.
_SYSTEM_MANAGED_FIELDS = frozenset(
    {"id", "created_by_hr_user_id", "created_at", "updated_at"}
)


class ExamTemplateUpdateError(Exception):
    """Base class for every failure this update service reports."""


class ExamTemplateUpdateValidationError(ExamTemplateUpdateError):
    """A supplied field violates a template field rule."""


class ExamTemplateImmutableFieldError(ExamTemplateUpdateError):
    """A payload attempted to change a system-managed column."""


def update_exam_template(
    db: Session,
    actor: AuthenticatedHR,
    *,
    template_id: int,
    request: ExamTemplateUpdate,
) -> ExamTemplateResponse:
    """Apply a partial update to one template's name and description.

    ``PATCH`` semantics: an omitted field keeps its persisted value, and only the
    fields present in ``model_fields_set`` are written.

    ``updated_at`` is not assigned here. The column declares ``onupdate=func.now()``
    so the database refreshes it on any UPDATE, and SQLAlchemy reads the new value
    back on flush. Writing it by hand would replace the database clock with the
    application clock and make the two disagree.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        template_id: The template to update.
        request: A validated partial update payload.

    Returns:
        The updated template as the HR response schema, with its question count
        counted from the database.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ExamTemplateNotFoundError: No template has that id.
        ExamTemplateImmutableFieldError: The payload names a system-managed field.
        ExamTemplateUpdateValidationError: A supplied field violates a field rule.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any read, so an unauthorized caller learns
    # nothing about which template ids exist.
    require_template_management_access(actor)

    supplied = request.model_fields_set
    updates = request.model_dump(exclude_unset=True)

    # Checked before the database is touched, so a rejected payload never reaches
    # a query. The schema forbids these names, so this only fires for a caller
    # that constructed the request object directly.
    forbidden = supplied & _SYSTEM_MANAGED_FIELDS
    if forbidden:
        raise ExamTemplateImmutableFieldError(
            "System-managed fields cannot be updated: "
            + ", ".join(sorted(forbidden))
        )

    if "name" in supplied:
        name = (updates["name"] or "").strip()
        if not name:
            # The database check constraint only requires ``length(name) >= 1``,
            # which a single space satisfies, so this is the check that makes
            # "not blank" true.
            raise ExamTemplateUpdateValidationError("Template name must not be blank")
        updates["name"] = name

    if "description" in supplied and updates["description"] is not None:
        # A blank description is stored as ``null`` so "no description" has one
        # representation rather than two.
        updates["description"] = updates["description"].strip() or None

    try:
        template = db.get(ExamTemplate, template_id)
        if template is None:
            raise ExamTemplateNotFoundError(
                f"Exam template {template_id} does not exist"
            )

        if not supplied:
            # An empty payload is a valid no-op rather than an error, matching
            # ``update_template_question``. Nothing is written, so ``updated_at``
            # is left alone: a request that changed nothing must not look like a
            # modification.
            logger.info(
                "exam_template_update_noop template_id=%s reason=empty_payload",
                template_id,
            )
            return build_template_response(db, template)

        for field_name in ("name", "description"):
            if field_name in supplied:
                setattr(template, field_name, updates[field_name])

        db.flush()
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding a half-applied update. The log line
        # carries the template id and a fixed reason only: no SQL, no bound
        # parameters, no driver message.
        db.rollback()
        logger.warning(
            "exam_template_update_failed template_id=%s reason=database_error",
            template_id,
        )
        raise

    logger.info(
        "exam_template_updated template_id=%s fields=%s",
        template_id,
        ",".join(sorted(supplied)),
    )
    return build_template_response(db, template)
