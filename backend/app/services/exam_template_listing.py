"""Read exam templates for authorized HR workflows.

This service exposes the template records themselves, not their questions. The
question bank is read through ``app.services.exam_template_question_listing``, and
the two are kept separate so a template listing never loads a question or an
option and never risks exposing an answer key in a summary view.

``question_count`` is counted from the persisted ``exam_template_questions`` rows
in the same statement that reads the templates. It is deliberately not a stored
counter: a denormalized count could drift from the rows it claims to describe,
and every caller of this listing is about to act on that number.

Candidate Snapshot isolation
----------------------------
Nothing here reads or writes ``exam_questions`` or ``exam_question_options``.
Those are invitation-owned Candidate Snapshots (Issue #338) and are not part of a
template's state, so a template listing cannot report on them or disturb them.

Transaction contract
--------------------
These functions perform no writes, never flush, and never commit. The caller owns
the transaction and the read is safe to run inside one.
"""

import logging

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.schemas.exam_template import ExamTemplateResponse
from app.services.exam_template_question_creation import (
    ExamTemplateNotFoundError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)

#: Default and maximum page size for the template listing.
#:
#: The bounds mirror ``GET /api/v1/accounts``, the only other paginated listing in
#: this backend, so a client can page both endpoints the same way.
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 100


def _question_count_subquery():
    """Return a scalar subquery counting each template's questions.

    A correlated scalar subquery is used rather than a ``GROUP BY`` join so a
    template with no questions still returns a row with a count of zero instead of
    being dropped or needing an outer join. The count is over
    ``exam_template_questions`` only: options are not counted, because the
    question count is what the listing reports.
    """

    return (
        select(func.count(ExamTemplateQuestion.id))
        .where(ExamTemplateQuestion.exam_template_id == ExamTemplate.id)
        .correlate(ExamTemplate)
        .scalar_subquery()
    )


def build_template_response(
    db: Session,
    template: ExamTemplate,
) -> ExamTemplateResponse:
    """Build the HR response for one already-loaded template.

    The question count is read from the database rather than from
    ``template.questions``, because that relationship may be unloaded or stale in
    the caller's session and loading it would pull every question and option into
    memory to produce a single integer.

    This is a read only helper: it never flushes and never commits.
    """

    question_count = db.scalar(
        select(func.count(ExamTemplateQuestion.id)).where(
            ExamTemplateQuestion.exam_template_id == template.id
        )
    )

    return ExamTemplateResponse(
        id=template.id,
        name=template.name,
        description=template.description,
        created_by_hr_user_id=template.created_by_hr_user_id,
        created_at=template.created_at,
        updated_at=template.updated_at,
        question_count=question_count or 0,
    )


def list_exam_templates(
    db: Session,
    actor: AuthenticatedHR,
    *,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[list[ExamTemplateResponse], int]:
    """List one page of templates in stable id order, with the total available.

    Authorization is checked before any database read. Ordering is by ascending
    ``id`` so paging is deterministic and a template cannot appear twice or be
    skipped between two requests that share a page size.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        page: One-based page number.
        page_size: Rows per page.

    Returns:
        A tuple of the page's templates and the total template count. ``total``
        counts every template, not just the page.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ValueError: ``page`` or ``page_size`` is out of range. The route validates
            both first, so this only fires for a direct service caller.
    """

    require_template_management_access(actor)

    if page < 1:
        raise ValueError("page must be a positive integer")
    if not 1 <= page_size <= MAX_PAGE_SIZE:
        raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")

    total = db.scalar(select(func.count()).select_from(ExamTemplate)) or 0

    rows = db.execute(
        select(
            ExamTemplate.id,
            ExamTemplate.name,
            ExamTemplate.description,
            ExamTemplate.created_by_hr_user_id,
            ExamTemplate.created_at,
            ExamTemplate.updated_at,
            _question_count_subquery().label("question_count"),
        )
        .order_by(ExamTemplate.id.asc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()

    items = [
        ExamTemplateResponse(
            id=row.id,
            name=row.name,
            description=row.description,
            created_by_hr_user_id=row.created_by_hr_user_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
            question_count=row.question_count or 0,
        )
        for row in rows
    ]
    return items, total


def get_exam_template(
    db: Session,
    actor: AuthenticatedHR,
    *,
    template_id: int,
) -> ExamTemplateResponse:
    """Return one template's details, including its actual question count.

    Authorization is checked before any database read, so an unauthorized caller
    learns nothing about which template ids exist.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        template_id: The template to read.

    Returns:
        The template as the HR response schema.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ExamTemplateNotFoundError: No template has that id.
    """

    require_template_management_access(actor)

    template = db.get(ExamTemplate, template_id)
    if template is None:
        raise ExamTemplateNotFoundError(
            f"Exam template {template_id} does not exist"
        )

    return build_template_response(db, template)
