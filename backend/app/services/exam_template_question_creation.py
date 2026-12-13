"""Create a question and its options inside a reusable ExamTemplate (Issue #68).

A template question is reusable content. It belongs to exactly one
``ExamTemplate`` and never to an ``Exam``: the ``exam_template_questions`` table
has no exam foreign key, and this service adds none. Exams retain their source
template association; candidate-specific question copies are created later,
when an invitation is registered. Editing a template here cannot mutate an
existing invitation snapshot.

There is no global question bank in this codebase and this service creates no
such record. Every question it writes is owned by the template passed in.

PRD position
------------
The approved PRD (FR-02, page 6) defines the question rules this service
enforces: 2 to 6 text options, exactly one correct option, a positive integer
score, mandatory question text, and an optional PNG/JPEG image. The PRD does not
describe a reusable template as a product concept; templates are an
architectural layer introduced by Issues #12 and #13. This service therefore
applies the FR-02 question rules unchanged to template content, and adds no
product rule the PRD does not state.

Validation is enforced here as well as in the Issue #67 schemas. The schemas are
the first gate for an HTTP request, but a service must not assume its caller
validated anything, and the tests construct payloads that bypass schema
validation on purpose to prove the service refuses them independently.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.models.exam_template_question_option import ExamTemplateQuestionOption
from app.schemas.exam_template_question import (
    MAX_OPTIONS,
    MIN_OPTIONS,
    ExamTemplateQuestionCreate,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)

#: Constraint that makes a template question position unique per template.
POSITION_CONSTRAINT = "uq_exam_template_questions_template_position"

#: Roles that may manage template content.
#:
#: The PRD role table (page 3) grants exam and question management to HR as a
#: single role and gives Technical Support no exam authority at all. The
#: application splits "HR" into three persisted roles, and none of them is
#: excluded from authoring questions, so all three are permitted. Technical
#: Support is not an ``HRRole`` member and can never reach this service through
#: the HR authentication dependency.
TEMPLATE_MANAGEMENT_ROLES = frozenset(
    {HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT}
)


class ExamTemplateQuestionError(Exception):
    """Base class for every failure this service reports."""


class ExamTemplateNotFoundError(ExamTemplateQuestionError):
    """No ExamTemplate exists for the requested identifier."""


class ExamTemplateAuthorizationError(ExamTemplateQuestionError):
    """The authenticated identity may not manage template content."""


class ExamTemplateQuestionValidationError(ExamTemplateQuestionError):
    """The requested question violates an FR-02 content rule."""


class ExamTemplateQuestionPositionConflictError(ExamTemplateQuestionError):
    """The template already holds a question at the requested position."""


def _actor_role(actor: AuthenticatedHR) -> HRRole:
    """Return the actor's persisted role, failing closed on anything unusable.

    The role is read from the authenticated identity that the session
    dependency resolved from persisted data. It is never taken from a request
    body, a header, or a caller-supplied string, so a client cannot promote
    itself by naming a role.
    """

    role = getattr(actor, "role", None)
    if not isinstance(role, HRRole):
        raise ExamTemplateAuthorizationError("authenticated role is not usable")
    return role


def require_template_management_access(actor: AuthenticatedHR) -> HRRole:
    """Require an authenticated HR identity that may author template content.

    Every persisted HR role is permitted, per the PRD role table. The check
    still exists and still fails closed: an identity whose role cannot be
    resolved to an ``HRRole`` is refused rather than treated as authorized by
    default, and this function is the single place a narrower rule would go if
    the product ever restricts template authoring to one role.
    """

    role = _actor_role(actor)
    if role not in TEMPLATE_MANAGEMENT_ROLES:
        raise ExamTemplateAuthorizationError(
            "template content management is not permitted"
        )
    return role


def _validate_question(request: ExamTemplateQuestionCreate) -> None:
    """Enforce the FR-02 content rules before anything is written.

    Every rule is checked here so a rejected request never reaches the database
    and never leaves a partially built object behind. The messages name the rule
    and never echo the submitted values.

    Types are checked as strictly as values. ``is_correct`` in particular must be
    a real ``bool``: the exactly-one-correct rule counts truthy values, so an
    untyped ``1`` or a ``"false"`` string would otherwise be counted as a correct
    option. The schema rejects those too, but this service does not assume its
    caller validated anything.
    """

    question_text = (request.question_text or "").strip()
    if not question_text:
        raise ExamTemplateQuestionValidationError("Question text must not be blank")

    if not isinstance(request.score, int) or isinstance(request.score, bool):
        raise ExamTemplateQuestionValidationError("Question score must be an integer")
    if request.score <= 0:
        raise ExamTemplateQuestionValidationError("Question score must be positive")

    if not isinstance(request.position, int) or isinstance(request.position, bool):
        raise ExamTemplateQuestionValidationError("Question position must be an integer")
    if request.position < 1:
        raise ExamTemplateQuestionValidationError(
            "Question position must be a positive integer"
        )

    if request.image_reference is not None and not request.image_reference.strip():
        raise ExamTemplateQuestionValidationError(
            "Question image reference must not be blank"
        )

    options = request.options
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise ExamTemplateQuestionValidationError(
            f"A question must have between {MIN_OPTIONS} and {MAX_OPTIONS} options"
        )

    for option in options:
        if not (option.option_text or "").strip():
            raise ExamTemplateQuestionValidationError(
                "Option text must not be blank"
            )
        if not isinstance(option.position, int) or isinstance(option.position, bool):
            raise ExamTemplateQuestionValidationError(
                "Option position must be an integer"
            )
        if option.position < 1:
            raise ExamTemplateQuestionValidationError(
                "Option position must be a positive integer"
            )
        # ``is_correct`` must be a real Boolean, not something merely truthy.
        # The count below is the reason: ``1`` and ``"false"`` are both truthy,
        # so an untyped value would be counted as a correct option and a payload
        # that says "false" could pass the exactly-one-correct rule. ``bool`` is
        # a subclass of ``int``, so the check is ``isinstance(value, bool)``
        # rather than an int check.
        if not isinstance(option.is_correct, bool):
            raise ExamTemplateQuestionValidationError(
                "Option correctness flag must be a boolean"
            )

    # The database enforces this per question too. Checking here turns what
    # would be an opaque integrity failure into a domain error the caller can
    # report, and keeps the rejection free of any database detail.
    positions = [option.position for option in options]
    if len(set(positions)) != len(positions):
        raise ExamTemplateQuestionValidationError(
            "Option positions must be unique within a question"
        )

    if sum(1 for option in options if option.is_correct) != 1:
        raise ExamTemplateQuestionValidationError(
            "Exactly one option must be correct"
        )


def _position_is_taken(db: Session, exam_template_id: int, position: int) -> bool:
    """Return whether the template already holds a question at ``position``.

    This is a pre-check that produces a clear domain error in the common case.
    It is not the guarantee: the unique constraint on
    ``(exam_template_id, position)`` is, and a concurrent insert that slips past
    this read is caught on flush and translated to the same error.
    """

    existing = db.scalar(
        select(ExamTemplateQuestion.id).where(
            ExamTemplateQuestion.exam_template_id == exam_template_id,
            ExamTemplateQuestion.position == position,
        )
    )
    return existing is not None


def _is_position_unique_violation(error: IntegrityError) -> bool:
    """Return whether an integrity failure is the template position constraint.

    Only that one constraint is translated. Any other integrity failure is a
    condition this service does not understand, so it is re-raised unchanged
    rather than being reported as a position conflict.
    """

    original = error.orig
    constraint_name = getattr(original, "constraint_name", None)
    if constraint_name is None:
        constraint_name = getattr(
            getattr(original, "diag", None), "constraint_name", None
        )
    if constraint_name == POSITION_CONSTRAINT:
        return True

    message = str(original)
    if POSITION_CONSTRAINT in message:
        return True
    # SQLite reports the columns rather than the constraint name.
    return (
        "UNIQUE constraint failed: "
        "exam_template_questions.exam_template_id, "
        "exam_template_questions.position" in message
    )


def create_template_question(
    db: Session,
    actor: AuthenticatedHR,
    *,
    exam_template_id: int,
    request: ExamTemplateQuestionCreate,
) -> ExamTemplateQuestion:
    """Create one question and its complete option set inside a template.

    The caller owns the transaction: this function flushes but never commits, so
    the route decides whether the change is kept. On any database failure the
    session is rolled back before the original exception is re-raised, so a
    failed call cannot leave a question without its options, or options without
    their question.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        exam_template_id: The template that will own the new question.
        request: A validated question payload.

    Returns:
        The persisted ``ExamTemplateQuestion`` with its options attached.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage template content.
        ExamTemplateNotFoundError: No template has that id.
        ExamTemplateQuestionValidationError: The payload violates an FR-02 rule.
        ExamTemplateQuestionPositionConflictError: The template already holds a
            question at that position.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any read, so an unauthorized caller learns
    # nothing about which template ids exist.
    require_template_management_access(actor)

    # Content rules are checked before the database is touched at all.
    _validate_question(request)

    try:
        template = db.get(ExamTemplate, exam_template_id)
        if template is None:
            raise ExamTemplateNotFoundError(
                f"Exam template {exam_template_id} does not exist"
            )

        if _position_is_taken(db, exam_template_id, request.position):
            raise ExamTemplateQuestionPositionConflictError(
                "A question already exists at that position in this template"
            )

        question = ExamTemplateQuestion(
            exam_template_id=exam_template_id,
            question_text=request.question_text.strip(),
            score=request.score,
            image_reference=(
                request.image_reference.strip()
                if request.image_reference is not None
                else None
            ),
            position=request.position,
        )
        # Attaching through the relationship sets the foreign key on each option
        # and leaves the collection populated on the returned object, so the
        # caller does not need a second query to read what it just wrote.
        question.options = [
            ExamTemplateQuestionOption(
                option_text=option.option_text.strip(),
                position=option.position,
                is_correct=option.is_correct,
            )
            for option in sorted(request.options, key=lambda item: item.position)
        ]

        # One flush for the whole graph: the question and its options are
        # inserted in the same unit of work, so they cannot be split across two
        # transactions.
        db.add(question)
        db.flush()
    except IntegrityError as error:
        # The unique constraint caught a concurrent insert that the pre-check
        # could not see. Anything else is not a position conflict and is
        # re-raised as the database failure it is.
        db.rollback()
        if _is_position_unique_violation(error):
            logger.info(
                "exam_template_question_rejected template_id=%s reason=position_conflict",
                exam_template_id,
            )
            raise ExamTemplateQuestionPositionConflictError(
                "A question already exists at that position in this template"
            ) from None
        logger.warning(
            "exam_template_question_failed template_id=%s reason=integrity_error",
            exam_template_id,
        )
        raise
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding half a question. The log line carries
        # the template id and a fixed reason only: no SQL, no bound parameters,
        # no driver message.
        db.rollback()
        logger.warning(
            "exam_template_question_failed template_id=%s reason=database_error",
            exam_template_id,
        )
        raise

    logger.info(
        "exam_template_question_created template_id=%s question_id=%s options=%s",
        exam_template_id,
        question.id,
        len(question.options),
    )
    return question
