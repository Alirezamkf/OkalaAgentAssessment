"""Read questions and answer options from one authorized exam template.

This service exposes reusable template content for authorized HR workflows. It
does not read the global question bank or actual exam snapshots, and it leaves
transaction ownership with the caller without flushing or committing.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.models.exam_template_question_option import ExamTemplateQuestionOption
from app.schemas.exam_template_question import (
    ExamTemplateQuestionResponse,
    TemplateQuestionOptionResponse,
)
from app.services.exam_template_question_creation import (
    ExamTemplateNotFoundError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR


def list_template_questions(
    db: Session,
    actor: AuthenticatedHR,
    *,
    exam_template_id: int,
) -> list[ExamTemplateQuestionResponse]:
    """List the ordered questions and options for one existing template.

    Authorization is checked before any database read. Questions are scoped to
    ``exam_template_id`` and ordered by position and then id; options are ordered
    by position and then id. The secondary identifiers make ordering
    deterministic even if persisted positions are ever duplicated.

    The returned existing HR response schema includes correctness flags and the
    optional opaque image reference. No ORM objects are modified and the caller
    retains control of the transaction.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage templates.
        ExamTemplateNotFoundError: The requested template does not exist.
    """

    require_template_management_access(actor)

    if db.get(ExamTemplate, exam_template_id) is None:
        raise ExamTemplateNotFoundError(
            f"Exam template {exam_template_id} does not exist"
        )

    rows = db.execute(
        select(ExamTemplateQuestion, ExamTemplateQuestionOption)
        .outerjoin(
            ExamTemplateQuestionOption,
            ExamTemplateQuestionOption.exam_template_question_id
            == ExamTemplateQuestion.id,
        )
        .where(ExamTemplateQuestion.exam_template_id == exam_template_id)
        .order_by(
            ExamTemplateQuestion.position,
            ExamTemplateQuestion.id,
            ExamTemplateQuestionOption.position,
            ExamTemplateQuestionOption.id,
        )
    ).all()

    grouped: dict[int, tuple[ExamTemplateQuestion, list[TemplateQuestionOptionResponse]]] = {}
    for question, option in rows:
        entry = grouped.get(question.id)
        if entry is None:
            entry = (question, [])
            grouped[question.id] = entry
        if option is not None:
            entry[1].append(TemplateQuestionOptionResponse.model_validate(option))

    return [
        ExamTemplateQuestionResponse(
            id=question.id,
            question_text=question.question_text,
            score=question.score,
            position=question.position,
            image_reference=question.image_reference,
            options=options,
        )
        for question, options in grouped.values()
    ]
