"""Exam publication validation service (Issue #75).

This module answers exactly one question: **is this exam's source template
content and configuration complete enough to be published?** It is a pure,
read-only predicate. It never writes, flushes, commits, or rolls back.

Governing PRD rules
-------------------
* **FR-08** (page 7, section 7.1) — publication is possible only when the exam
  has at least one complete question, exactly one correct option per question, a
  positive score, a duration between 20 and 25 minutes, and a valid link window.
  The window end must be after its start. When validation fails the status
  remains ``Created``.
* **FR-02** (page 6, section 7.1) — every question is multiple-choice and
  single-answer; question text is required; a question has 2 to 6 options;
  options have text; exactly one option is correct; the score is a positive
  integer. FR-08's phrase "complete question" is defined by these rules, and
  **DD-03** (page 15) restates them for publication.
* **FR-04** (page 6, section 7.1) and **DD-01** (page 15) — the duration is an
  integer from 20 through 25 minutes, defaulting to 25.

Deliberately **not** validated, because the PRD does not require it
------------------------------------------------------------------
* ``available_from`` is **not** required to be in the future. FR-08 requires
  only ``available_until > available_from``. Requiring a future start would
  invent a rule the approved document does not contain.
* There is **no** total-score or maximum-score rule for publication. FR-25 and
  FR-28 define scoring and the export's max-score column; neither gates
  publication.
* The optional question image is **not** validated. FR-02 ties PNG/JPEG to the
  upload path, and ``image_reference`` is an opaque storage identifier at this
  layer.
* No AI, LLM, or external service is consulted. Question generation, improvement
  and quality control are explicitly outside the MVP (section 3.2, DD-21).

Lifecycle status is deliberately out of scope
---------------------------------------------
Issue #75's scope mentions validating "Exam lifecycle" requirements, but the
approved PRD does not define a complete set of status-based publication guards:

* FR-08 gates on content and configuration only, and states that a *failed*
  validation leaves the exam in ``Created``.
* Section 6.1 defines ``Cancelled`` as "a new start is not possible and open
  attempts become ``Cancelled``". It never says whether a ``Cancelled`` exam may
  be published.
* Section 5.1 step 7 establishes that HR may revert a publication while no
  attempt has started, which implies ``Published -> Created`` is legal, but the
  PRD names no validation guard for it.

This service therefore accepts an exam in **any** status and reports only
content and configuration violations. It does not assume that ``Cancelled``
exams are unpublishable and it does not model ``Published -> Created``. Those
transitions belong to the publish-transition task, where the product owner can
resolve the ambiguity once. Adding a status gate here would be inventing product
behaviour.

Relationship to other validators
--------------------------------
The same content rules already exist in three places, each for a different
subject, and none of them can be reused unchanged:

* ``app.services.exam_name.validate_template_question_options`` validates
  *template* options but raises on the first problem. Publication validation
  collects all violations for HR.
* ``app.schemas.exam_template_question`` validates HR input at the API boundary,
  before persistence.

The shared bounds are imported rather than restated: ``MIN_OPTIONS`` /
``MAX_OPTIONS`` from ``app.schemas.exam_template_question`` and
``MIN_DURATION_MINUTES`` / ``MAX_DURATION_MINUTES`` from ``app.schemas.exam``.
The blank-text rule mirrors ``_non_empty_text`` in
``app/schemas/exam_template_question.py`` (strip, then require non-empty).

Candidate snapshot independence
-------------------------------
Validation reads only the source template attached to the Exam. It neither reads
nor creates invitation-owned Candidate Snapshot rows.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.exam import Exam
from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.schemas.exam import MAX_DURATION_MINUTES, MIN_DURATION_MINUTES
from app.schemas.exam_template_question import MAX_OPTIONS, MIN_OPTIONS

logger = logging.getLogger(__name__)

__all__ = [
    "ExamPublicationNotFoundError",
    "ExamPublicationValidation",
    "ExamPublicationValidationError",
    "ExamPublicationViolation",
    "ExamPublicationViolationCode",
    "validate_exam_for_publication",
]


class ExamPublicationValidationError(Exception):
    """Base class for every failure the publication validation service reports."""


class ExamPublicationNotFoundError(ExamPublicationValidationError):
    """The requested exam does not exist.

    A missing exam is a distinct domain failure, not a validation violation: the
    caller cannot validate content that was never created, and it needs to tell
    "no such exam" apart from "this exam is not ready".
    """


class ExamPublicationViolationCode(str, Enum):
    """Stable machine-readable codes for each FR-08 / FR-02 failure.

    The codes are part of the contract so a caller can branch on them without
    parsing prose. The accompanying ``detail`` text is fixed and carries no
    submitted content, no SQL, and no internal path.
    """

    NO_QUESTIONS = "no_questions"
    TEMPLATE_NOT_FOUND = "template_not_found"
    QUESTION_TEXT_EMPTY = "question_text_empty"
    QUESTION_SCORE_NOT_POSITIVE = "question_score_not_positive"
    QUESTION_OPTION_COUNT = "question_option_count"
    OPTION_TEXT_EMPTY = "option_text_empty"
    QUESTION_CORRECT_OPTION_COUNT = "question_correct_option_count"
    EXAM_DURATION_OUT_OF_RANGE = "exam_duration_out_of_range"
    EXAM_WINDOW_INVALID = "exam_window_invalid"


@dataclass(frozen=True)
class ExamPublicationViolation:
    """One reason the exam cannot be published.

    ``question_id`` is ``None`` for exam-level violations and the offending
    ``ExamTemplateQuestion.id`` for question-level ones, so HR can be pointed
    at the exact source question that needs fixing.
    """

    code: ExamPublicationViolationCode
    question_id: int | None
    detail: str


@dataclass(frozen=True)
class ExamPublicationValidation:
    """The complete, deterministic outcome of one validation run.

    ``violations`` is empty exactly when the exam is publishable. Every violation
    found is reported, not just the first, because FR-08 says the errors are
    shown to HR and HR needs the whole list to fix the exam in one pass.
    """

    exam_id: int
    violations: tuple[ExamPublicationViolation, ...]

    @property
    def is_publishable(self) -> bool:
        """Report whether the exam passed every content and configuration rule."""

        return not self.violations


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp so two values can be compared safely.

    PostgreSQL returns timezone-aware values, but SQLite drops ``tzinfo`` on
    round-trip. Comparing an aware value with a naive one raises ``TypeError``,
    so both sides are normalized here. A naive value is treated as UTC, which is
    what the column stores. This mirrors ``app.services.exam_update._as_utc``.
    """

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _is_blank(value: object) -> bool:
    """Report whether a text field is missing or whitespace-only.

    Mirrors the project's ``_non_empty_text`` convention (strip, then require
    non-empty) without importing that private helper. A ``None`` is blank too:
    the columns are ``NOT NULL``, but a caller may validate a detached object.
    """

    if value is None:
        return True
    return not str(value).strip()


def _is_positive_int(value: object) -> bool:
    """Report whether a value is a real integer greater than zero.

    ``bool`` is excluded explicitly: it is an ``int`` subclass in Python, and
    ``True`` must not be accepted as a score of 1.
    """

    if isinstance(value, bool):
        return False
    return isinstance(value, int) and value > 0


def _is_int_in_duration_range(value: object) -> bool:
    """Report whether a value is an integer inside FR-04's 20-25 minute range."""

    if isinstance(value, bool):
        return False
    if not isinstance(value, int):
        return False
    return MIN_DURATION_MINUTES <= value <= MAX_DURATION_MINUTES


def _exam_level_violations(exam: Exam) -> list[ExamPublicationViolation]:
    """Check the exam's own configuration: duration (FR-04) and window (FR-08)."""

    violations: list[ExamPublicationViolation] = []

    if not _is_int_in_duration_range(exam.duration_minutes):
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.EXAM_DURATION_OUT_OF_RANGE,
                question_id=None,
                detail=(
                    f"Exam duration must be between {MIN_DURATION_MINUTES} and "
                    f"{MAX_DURATION_MINUTES} minutes"
                ),
            )
        )

    available_from = exam.available_from
    available_until = exam.available_until
    if available_from is None or available_until is None:
        window_invalid = True
    else:
        window_invalid = _as_utc(available_until) <= _as_utc(available_from)

    if window_invalid:
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.EXAM_WINDOW_INVALID,
                question_id=None,
                detail="available_until must be later than available_from",
            )
        )

    return violations


def _question_violations(
    question: ExamTemplateQuestion,
) -> list[ExamPublicationViolation]:
    """Check one template question against FR-02 and DD-03."""

    violations: list[ExamPublicationViolation] = []
    question_id = question.id

    if _is_blank(question.question_text):
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.QUESTION_TEXT_EMPTY,
                question_id=question_id,
                detail="Question text must not be blank",
            )
        )

    if not _is_positive_int(question.score):
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.QUESTION_SCORE_NOT_POSITIVE,
                question_id=question_id,
                detail="Question score must be a positive integer",
            )
        )

    options = list(question.options)

    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.QUESTION_OPTION_COUNT,
                question_id=question_id,
                detail=(
                    f"Question must have between {MIN_OPTIONS} and "
                    f"{MAX_OPTIONS} options"
                ),
            )
        )

    if any(_is_blank(option.option_text) for option in options):
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.OPTION_TEXT_EMPTY,
                question_id=question_id,
                detail="Option text must not be blank",
            )
        )

    # The database enforces at most one correct option through a partial unique
    # index. It does not enforce at least one, so zero correct options must be
    # rejected here.
    correct_count = sum(1 for option in options if option.is_correct)
    if correct_count != 1:
        violations.append(
            ExamPublicationViolation(
                code=ExamPublicationViolationCode.QUESTION_CORRECT_OPTION_COUNT,
                question_id=question_id,
                detail="Question must have exactly one correct option",
            )
        )

    return violations


def validate_exam_for_publication(
    db: Session,
    *,
    exam_id: int,
) -> ExamPublicationValidation:
    """Validate the Exam's associated template and configuration for publication.

    Questions and options are loaded from the Exam's ``ExamTemplate``. No
    invitation-owned Candidate Snapshot is read or created.

    Args:
        db: Caller-owned session. This function performs reads only; it does not
            flush, commit, or roll back, and it takes no row lock because it
            writes nothing.
        exam_id: The exam to validate.

    Returns:
        An ``ExamPublicationValidation`` carrying every violation found, in a
        deterministic order: exam-level violations first, then each source
        question in ascending ``id`` order with its own violations in a fixed
        sequence.

    Raises:
        ExamPublicationNotFoundError: No exam exists with that id.
    """

    with db.no_autoflush:
        exam = db.scalars(select(Exam).where(Exam.id == exam_id)).one_or_none()
        if exam is None:
            logger.warning("exam_publication_validation_rejected reason=exam_not_found")
            raise ExamPublicationNotFoundError("Exam does not exist")

        violations = _exam_level_violations(exam)
        template = None
        if exam.exam_template_id is not None:
            template = db.scalars(
                select(ExamTemplate).where(
                    ExamTemplate.id == exam.exam_template_id
                )
            ).one_or_none()

        if template is None:
            violations.append(
                ExamPublicationViolation(
                    code=ExamPublicationViolationCode.TEMPLATE_NOT_FOUND,
                    question_id=None,
                    detail="Exam must be associated with an existing template",
                )
            )
        else:
            questions = db.scalars(
                select(ExamTemplateQuestion)
                .where(
                    ExamTemplateQuestion.exam_template_id == template.id
                )
                .order_by(ExamTemplateQuestion.id)
                .options(selectinload(ExamTemplateQuestion.options))
            ).all()

            if not questions:
                violations.append(
                    ExamPublicationViolation(
                        code=ExamPublicationViolationCode.NO_QUESTIONS,
                        question_id=None,
                        detail="Exam template must contain at least one question",
                    )
                )

            for question in questions:
                violations.extend(_question_violations(question))

    result = ExamPublicationValidation(
        exam_id=exam_id,
        violations=tuple(violations),
    )

    if result.is_publishable:
        logger.info("exam_publication_validation_passed exam_id=%s", exam_id)
    else:
        # Log the codes only. Question text, option text, and scores are content
        # and must not reach a log line (NFR-08 keeps question text out of logs).
        logger.info(
            "exam_publication_validation_failed exam_id=%s violation_count=%s codes=%s",
            exam_id,
            len(result.violations),
            ",".join(sorted({violation.code.value for violation in result.violations})),
        )

    return result
