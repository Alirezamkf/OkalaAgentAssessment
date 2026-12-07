"""Update one question and its options inside a reusable ExamTemplate (Issue #70).

A template question is reusable content owned by exactly one ``ExamTemplate``.
This service edits that content and nothing else.

PRD position
------------
FR-02 (page 6) governs question content: mandatory question text, an optional
PNG/JPEG image, 2 to 6 text options, exactly one correct option, and a positive
integer score. Every one of those rules is enforced here for a supplied
replacement collection, and for each individually supplied field.

FR-01 (page 6) locks the questions, the answer key, the duration, and the
availability window of an **actual exam** once its first attempt enters
``In Progress``. That rule is about exams, not about reusable templates: the PRD
describes no lock on template content, and a template has no attempts at all.
Applying FR-01 here would invent a restriction the PRD does not state, so this
service deliberately does not enforce it. The exam-level lock stays where it
belongs, in ``app.services.exam_update``.

FR-05 (page 6) says question order is randomized per attempt and then fixed. The
PRD therefore does not define a persisted template-question ``position`` as the
product's authoritative exam order; that column and its uniqueness constraint
come from Issue #12. This service preserves the constraint and rejects
duplicate positions, but attaches no product semantics to the value.

Snapshot immutability
---------------------
An actual exam holds independent copies (``ExamQuestion`` and
``ExamQuestionOption``) with no foreign key back to the template. Copying happens
once, in ``create_exam_from_template``. Editing a template question therefore
cannot reach an existing exam, and this service adds no relationship, no
propagation query, and no update against exam-owned tables. The immutability is
structural, and the tests prove it against the real copying implementation.

Transaction contract
--------------------
The caller owns the transaction: this function flushes but never commits, so the
route decides whether the change is kept. On a database failure the session is
rolled back before the original exception is re-raised, matching
``create_template_question`` and ``update_exam``. That rollback discards the
caller's whole unit of work, not just this call, so a caller must not hold
unrelated pending work in the same session when it calls this service.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.models.exam_template_question_option import ExamTemplateQuestionOption
from app.schemas.exam_template_question import MAX_OPTIONS, MIN_OPTIONS
from app.schemas.exam_template_question_update import ExamTemplateQuestionUpdate
from app.services.exam_template_question_creation import (
    POSITION_CONSTRAINT as QUESTION_POSITION_CONSTRAINT,
)
from app.services.exam_template_question_creation import (
    ExamTemplateNotFoundError,
    ExamTemplateQuestionPositionConflictError,
    ExamTemplateQuestionValidationError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR

logger = logging.getLogger(__name__)

#: Constraint that makes an option position unique per question.
OPTION_POSITION_CONSTRAINT = "uq_exam_template_question_options_question_position"

#: Columns a caller may never set through this service.
#:
#: ``exam_template_id`` is absent on purpose: moving a question to another
#: template is not an update, and the schema already forbids the field. It is
#: listed here so a hand-built payload cannot slip it through either.
_SYSTEM_MANAGED_FIELDS = frozenset(
    {"id", "exam_template_id", "created_at", "updated_at"}
)


class ExamTemplateQuestionUpdateError(Exception):
    """Base class for every failure this service reports."""


class ExamTemplateQuestionNotFoundError(ExamTemplateQuestionUpdateError):
    """No question with that id exists in the specified template.

    A question that exists in a *different* template reports this same error.
    The lookup is scoped by ``(question id, template id)``, so the two cases are
    indistinguishable from outside. That is deliberate: reporting "this question
    exists, but not in your template" would disclose the existence of another
    template's content to a caller who cannot see it.
    """


class ExamTemplateQuestionOptionPositionConflictError(ExamTemplateQuestionUpdateError):
    """A replacement collection reuses an option position within one question."""


def _constraint_name(error: IntegrityError) -> str | None:
    """Return the violated constraint name when the driver exposes one."""

    original = error.orig
    name = getattr(original, "constraint_name", None)
    if name is None:
        name = getattr(getattr(original, "diag", None), "constraint_name", None)
    return name


def _is_question_position_violation(error: IntegrityError) -> bool:
    """Return whether the failure is the template question-position constraint.

    Only that one constraint is translated. Any other integrity failure is a
    condition this service does not understand and is re-raised unchanged.
    """

    name = _constraint_name(error)
    if name == QUESTION_POSITION_CONSTRAINT:
        return True

    message = str(error.orig)
    if QUESTION_POSITION_CONSTRAINT in message:
        return True
    # SQLite reports the columns rather than the constraint name.
    return (
        "UNIQUE constraint failed: "
        "exam_template_questions.exam_template_id, "
        "exam_template_questions.position" in message
    )


def _is_option_position_violation(error: IntegrityError) -> bool:
    """Return whether the failure is the per-question option-position constraint."""

    name = _constraint_name(error)
    if name == OPTION_POSITION_CONSTRAINT:
        return True

    message = str(error.orig)
    if OPTION_POSITION_CONSTRAINT in message:
        return True
    return (
        "UNIQUE constraint failed: "
        "exam_template_question_options.exam_template_question_id, "
        "exam_template_question_options.position" in message
    )


def _validate_text(value, label: str) -> str:
    """Return the trimmed text, or raise when it is not a non-blank string."""

    if not isinstance(value, str):
        raise ExamTemplateQuestionValidationError(f"{label} must be text")
    trimmed = value.strip()
    if not trimmed:
        raise ExamTemplateQuestionValidationError(f"{label} must not be blank")
    return trimmed


def _validate_positive_int(value, label: str) -> int:
    """Return the value, or raise when it is not a real positive integer.

    ``bool`` is a subclass of ``int``, so ``True`` would otherwise arrive as
    ``1`` and pass a naive check.
    """

    if not isinstance(value, int) or isinstance(value, bool):
        raise ExamTemplateQuestionValidationError(f"{label} must be an integer")
    if value < 1:
        raise ExamTemplateQuestionValidationError(
            f"{label} must be a positive integer"
        )
    return value


def _validate_replacement_options(options) -> None:
    """Enforce the FR-02 option rules on a complete replacement collection.

    The schema rejects these too, but this service does not assume its caller
    validated anything, so a hand-built payload is refused here as well.
    """

    if not isinstance(options, list):
        raise ExamTemplateQuestionValidationError("Options must be a list")

    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise ExamTemplateQuestionValidationError(
            f"A question must have between {MIN_OPTIONS} and {MAX_OPTIONS} options"
        )

    for option in options:
        _validate_text(getattr(option, "option_text", None), "Option text")
        _validate_positive_int(getattr(option, "position", None), "Option position")
        # ``is_correct`` must be a real Boolean. The exactly-one-correct rule
        # counts truthy values, so an untyped ``1`` or a ``"false"`` string
        # would otherwise be counted as a correct option.
        if not isinstance(getattr(option, "is_correct", None), bool):
            raise ExamTemplateQuestionValidationError(
                "Option correctness flag must be a boolean"
            )

    positions = [option.position for option in options]
    if len(set(positions)) != len(positions):
        raise ExamTemplateQuestionValidationError(
            "Option positions must be unique within a question"
        )

    if sum(1 for option in options if option.is_correct) != 1:
        raise ExamTemplateQuestionValidationError(
            "Exactly one option must be correct"
        )


def _validate_update(request: ExamTemplateQuestionUpdate) -> None:
    """Enforce the FR-02 rules for every field the payload actually supplies.

    Only supplied fields are checked. An omitted field keeps its persisted value,
    which was already valid when it was written, so there is nothing to validate
    for it and no rule is invented for the merged state.
    """

    supplied = request.model_fields_set

    for field_name in sorted(supplied & _SYSTEM_MANAGED_FIELDS):
        raise ExamTemplateQuestionValidationError(
            f"{field_name} is system-managed and cannot be updated"
        )

    if "question_text" in supplied:
        _validate_text(request.question_text, "Question text")

    if "score" in supplied:
        _validate_positive_int(request.score, "Question score")

    if "position" in supplied:
        _validate_positive_int(request.position, "Question position")

    if "image_reference" in supplied and request.image_reference is not None:
        # An explicit ``None`` is meaningful here: it clears the image, and the
        # column is nullable. Only a supplied non-null value must be non-blank.
        _validate_text(request.image_reference, "Question image reference")

    if "options" in supplied:
        _validate_replacement_options(request.options)


def _load_question_for_update(
    db: Session,
    *,
    exam_template_id: int,
    question_id: int,
) -> ExamTemplateQuestion | None:
    """Load one question scoped to its template, locking the row.

    The lookup is scoped by template id, so a question belonging to another
    template is simply not found. ``FOR UPDATE`` serializes concurrent updates of
    the same question on PostgreSQL; SQLite ignores the clause, so the SQLite
    tests verify behaviour rather than that guarantee.
    """

    return db.scalars(
        select(ExamTemplateQuestion)
        .where(ExamTemplateQuestion.id == question_id)
        .where(ExamTemplateQuestion.exam_template_id == exam_template_id)
        .with_for_update()
    ).first()


def _position_is_taken(
    db: Session,
    *,
    exam_template_id: int,
    position: int,
    exclude_question_id: int,
) -> bool:
    """Return whether another question in the template holds ``position``.

    A pre-check that produces a clear domain error in the common case. It is not
    the guarantee: the unique constraint on ``(exam_template_id, position)`` is,
    and a concurrent update that slips past this read is caught on flush and
    translated to the same error.
    """

    existing = db.scalar(
        select(ExamTemplateQuestion.id)
        .where(ExamTemplateQuestion.exam_template_id == exam_template_id)
        .where(ExamTemplateQuestion.position == position)
        .where(ExamTemplateQuestion.id != exclude_question_id)
    )
    return existing is not None


def _replace_options(
    db: Session,
    question: ExamTemplateQuestion,
    options,
) -> None:
    """Replace the whole option collection in two phases.

    A single flush cannot do this. SQLAlchemy orders INSERTs before DELETEs
    within one flush, so writing the new options while the old ones still exist
    violates the unique constraint on ``(exam_template_question_id, position)``
    whenever a position is reused. Clearing the collection and flushing first
    emits the DELETEs, and the new rows then insert into free positions.

    Both phases are inside the caller's transaction, so the intermediate empty
    state is never visible outside it, and a failure in either phase rolls the
    whole replacement back.
    """

    question.options = []
    db.flush()

    question.options = [
        ExamTemplateQuestionOption(
            option_text=option.option_text.strip(),
            position=option.position,
            is_correct=option.is_correct,
        )
        for option in sorted(options, key=lambda item: item.position)
    ]
    db.flush()


def update_template_question(
    db: Session,
    actor: AuthenticatedHR,
    *,
    exam_template_id: int,
    question_id: int,
    request: ExamTemplateQuestionUpdate,
) -> ExamTemplateQuestion:
    """Apply a partial update to one template question and flush it.

    The caller owns the transaction: this function flushes but never commits.

    Only fields present in the payload are written. An omitted field keeps its
    persisted value, which is why the update is driven by
    ``model_fields_set`` and ``model_dump(exclude_unset=True)`` rather than a
    bare dump that would write ``None`` over every omitted column.

    A supplied ``options`` collection is a complete replacement, never an
    option-level patch. An omitted ``options`` leaves the persisted collection
    untouched and is never read as an empty replacement.

    An empty payload is a no-op: the question is returned unchanged and nothing
    is written. The lookup still runs first, so an empty payload against a
    missing question reports not-found instead of a success. The PRD does not
    define an empty update, and a no-op is the behaviour that cannot contradict
    it, matching ``update_exam``.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state.
        exam_template_id: The template that must own the question.
        question_id: Persistent identifier of the question to update.
        request: A validated partial update payload.

    Returns:
        The updated, flushed ``ExamTemplateQuestion``.

    Raises:
        ExamTemplateAuthorizationError: The actor may not manage template content.
        ExamTemplateNotFoundError: No template has that id.
        ExamTemplateQuestionNotFoundError: No question has that id in that
            template, including a question that belongs to another template.
        ExamTemplateQuestionValidationError: A supplied field or replacement
            collection violates an FR-02 rule.
        ExamTemplateQuestionPositionConflictError: Another question in the
            template already holds the requested position.
        ExamTemplateQuestionOptionPositionConflictError: The replacement
            collection reuses an option position.
        SQLAlchemyError: A database failure, after the session is rolled back.
            The original exception is re-raised unchanged.
    """

    # Authorization runs before any read, so an unauthorized caller learns
    # nothing about which templates or questions exist.
    require_template_management_access(actor)

    # Content rules are checked before the database is touched at all.
    _validate_update(request)

    supplied = request.model_fields_set
    updates = request.model_dump(exclude_unset=True)

    try:
        template = db.get(ExamTemplate, exam_template_id)
        if template is None:
            raise ExamTemplateNotFoundError(
                f"Exam template {exam_template_id} does not exist"
            )

        question = _load_question_for_update(
            db, exam_template_id=exam_template_id, question_id=question_id
        )
        if question is None:
            raise ExamTemplateQuestionNotFoundError(
                f"Question {question_id} does not exist in template {exam_template_id}"
            )

        if not supplied:
            logger.info(
                "exam_template_question_update_noop template_id=%s question_id=%s "
                "reason=empty_payload",
                exam_template_id,
                question_id,
            )
            return question

        if "position" in supplied and updates["position"] != question.position:
            if _position_is_taken(
                db,
                exam_template_id=exam_template_id,
                position=updates["position"],
                exclude_question_id=question.id,
            ):
                raise ExamTemplateQuestionPositionConflictError(
                    "Another question already exists at that position in this template"
                )

        for field_name in ("question_text", "score", "position", "image_reference"):
            if field_name in supplied:
                value = updates[field_name]
                if field_name in ("question_text", "image_reference") and value is not None:
                    value = value.strip()
                setattr(question, field_name, value)

        if "options" in supplied:
            _replace_options(db, question, request.options)
        else:
            db.flush()
    except IntegrityError as error:
        # A concurrent change beat the pre-check. Only the two constraints this
        # service understands are translated; anything else is re-raised as the
        # database failure it is.
        db.rollback()
        if _is_question_position_violation(error):
            logger.info(
                "exam_template_question_update_rejected template_id=%s question_id=%s "
                "reason=position_conflict",
                exam_template_id,
                question_id,
            )
            raise ExamTemplateQuestionPositionConflictError(
                "Another question already exists at that position in this template"
            ) from None
        if _is_option_position_violation(error):
            logger.info(
                "exam_template_question_update_rejected template_id=%s question_id=%s "
                "reason=option_position_conflict",
                exam_template_id,
                question_id,
            )
            raise ExamTemplateQuestionOptionPositionConflictError(
                "Option positions must be unique within a question"
            ) from None
        logger.warning(
            "exam_template_question_update_failed template_id=%s question_id=%s "
            "reason=integrity_error",
            exam_template_id,
            question_id,
        )
        raise
    except SQLAlchemyError:
        # The failed unit of work is discarded before re-raising, so the caller
        # never inherits a session holding a half-replaced question. The log line
        # carries ids and a fixed reason only: no SQL, no bound parameters, no
        # driver message.
        db.rollback()
        logger.warning(
            "exam_template_question_update_failed template_id=%s question_id=%s "
            "reason=database_error",
            exam_template_id,
            question_id,
        )
        raise

    logger.info(
        "exam_template_question_updated template_id=%s question_id=%s fields=%s",
        exam_template_id,
        question_id,
        ",".join(sorted(supplied)),
    )
    return question
