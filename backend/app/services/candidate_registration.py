"""Issue #80: register a candidate and snapshot selected template questions.

The service composes existing, already-tested components:

* ``candidate_identity`` for conservative candidate reuse;
* ``invitation_token`` for 256-bit tokens, SHA-256 digests and collision handling;
* invitation-owned copies of selected ``ExamTemplateQuestion`` records.

It deliberately does not commit the caller-owned session. The whole operation
runs inside a SAVEPOINT so a failure cannot leave a partial candidate,
invitation, or question snapshot behind.
"""

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models.exam import Exam
from app.models.exam_invitation import ExamInvitation
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.models.exam_template import ExamTemplate
from app.models.exam_template_question import ExamTemplateQuestion
from app.schemas.candidate import CandidateInvitationRequest, CandidateInvitationResponse
from app.services.candidate_identity import (
    get_or_create_candidate,
    resolve_candidate,
)
from app.services.invitation_token import (
    InvitationTokenUnavailableError,
    allocate_unique_invitation_token,
    hash_invitation_token,
    translate_token_conflict,
)

MAX_TOKEN_PERSIST_ATTEMPTS = 5
MIN_OPTIONS = 2
MAX_OPTIONS = 6


class CandidateRegistrationError(ValueError):
    """Base class for rejected candidate registrations."""


class ExamNotFoundError(CandidateRegistrationError):
    """The requested actual Exam does not exist."""


class InvalidQuestionSelectionError(CandidateRegistrationError):
    """The HR-selected template question subset is missing or invalid."""


class CandidateIdentityConflictError(CandidateRegistrationError):
    """Identity details match conflicting or ambiguous candidate records."""


def _validate_template_question_ids(
    template_question_ids: list[int],
) -> list[int]:
    """Reject empty or duplicate IDs even when the service is called directly."""
    if not template_question_ids:
        raise InvalidQuestionSelectionError(
            "At least one exam template question is required"
        )

    normalized = [int(question_id) for question_id in template_question_ids]
    if any(question_id < 1 for question_id in normalized):
        raise InvalidQuestionSelectionError(
            "Exam template question IDs must be positive"
        )
    if len(normalized) != len(set(normalized)):
        raise InvalidQuestionSelectionError(
            "Exam template question IDs must be unique"
        )
    return normalized


def _validate_template_question(question: ExamTemplateQuestion) -> None:
    """Validate a template question before copying it into an invitation."""
    if question.score is None or question.score <= 0:
        raise InvalidQuestionSelectionError(
            f"Exam template question {question.id} must have a positive score"
        )

    options = list(question.options)
    if not MIN_OPTIONS <= len(options) <= MAX_OPTIONS:
        raise InvalidQuestionSelectionError(
            f"Exam template question {question.id} must have between "
            f"{MIN_OPTIONS} and {MAX_OPTIONS} options"
        )

    for option in options:
        if not option.option_text or not option.option_text.strip():
            raise InvalidQuestionSelectionError(
                f"Exam template question {question.id} has an empty option"
            )

    correct = sum(1 for option in options if option.is_correct)
    if correct != 1:
        raise InvalidQuestionSelectionError(
            f"Exam template question {question.id} must have exactly one "
            "correct option"
        )


def _load_and_validate_template_questions(
    db: Session,
    *,
    exam: Exam,
    template_question_ids: list[int],
) -> list[ExamTemplateQuestion]:
    """Load only questions owned by the exam's template and validate each one."""
    if exam.exam_template_id is None or db.get(
        ExamTemplate, exam.exam_template_id
    ) is None:
        raise InvalidQuestionSelectionError(
            "The target exam does not have an available question template"
        )

    rows = db.scalars(
        select(ExamTemplateQuestion)
        .where(
            ExamTemplateQuestion.exam_template_id == exam.exam_template_id,
            ExamTemplateQuestion.id.in_(template_question_ids),
        )
        .options(selectinload(ExamTemplateQuestion.options))
    ).all()
    questions = list(rows)

    found_ids = {question.id for question in questions}
    missing = [
        question_id
        for question_id in template_question_ids
        if question_id not in found_ids
    ]
    if missing:
        raise InvalidQuestionSelectionError(
            "Every selected question must belong to the target exam template"
        )

    by_id = {question.id: question for question in questions}
    ordered = [by_id[question_id] for question_id in template_question_ids]
    for question in ordered:
        _validate_template_question(question)
    return ordered


def _persist_invitation(
    db: Session,
    *,
    candidate_id: int,
    exam: Exam,
    expires_at: datetime,
    template_questions: list[ExamTemplateQuestion],
) -> tuple[ExamInvitation, str]:
    """Create an invitation and independent question/option snapshots.

    Returns the persisted invitation and the raw token. The raw token is the only
    copy that will ever exist: it is not stored on the ORM object, not written to
    a column, and not retained anywhere else, so the caller must hand it straight
    to the authorized HR response (PRD section 5.1 step 6).
    """
    for _ in range(MAX_TOKEN_PERSIST_ATTEMPTS):
        raw_token = allocate_unique_invitation_token(db)
        digest = hash_invitation_token(raw_token)
        invitation = ExamInvitation(
            candidate_id=candidate_id,
            exam_id=exam.id,
            token_hash=digest,
            created_at=datetime.now(timezone.utc),
            expires_at=expires_at,
        )
        savepoint = db.begin_nested()
        try:
            # A nested savepoint isolates a single token insert. A collision
            # rolls back only that insert, not the candidate changes made
            # earlier in the outer savepoint. Create it before adding the row:
            # begin_nested() flushes pre-existing pending state before opening
            # the savepoint, so the token insert must not yet be pending.
            with savepoint:
                db.add(invitation)
                db.flush()
        except IntegrityError as error:
            # Exiting the savepoint context has already rolled back and removed
            # the failed pending insert from the Session. Do not expunge or
            # manually roll back here: either can mask the original failure or
            # disturb the caller-owned outer transaction before the retry.
            try:
                # Only the exact token-hash conflict is a retryable collision.
                translate_token_conflict(error)
            except InvitationTokenUnavailableError:
                continue
            raise

        for source_question in template_questions:
            snapshot_question = ExamQuestion(
                exam_invitation_id=invitation.id,
                text=source_question.question_text,
                score=source_question.score,
                image_reference=source_question.image_reference,
            )
            db.add(snapshot_question)
            db.flush()

            for source_option in sorted(
                source_question.options,
                key=lambda option: option.position,
            ):
                db.add(
                    ExamQuestionOption(
                        exam_invitation_id=invitation.id,
                        exam_question_id=snapshot_question.id,
                        text=source_option.option_text,
                        is_correct=source_option.is_correct,
                        position=source_option.position,
                    )
                )
        db.flush()
        return invitation, raw_token

    raise InvitationTokenUnavailableError()


def register_candidate_for_exam(
    db: Session,
    request: CandidateInvitationRequest,
    *,
    expires_at: datetime,
) -> CandidateInvitationResponse:
    """Register/reuse a candidate and create one independent exam invitation.

    Args:
        db: Caller-owned SQLAlchemy session. It is never committed here.
        request: Already-validated HR registration request.
        expires_at: Explicit invitation expiry supplied by the caller. Issue #80
            defines no expiration policy, so the service does not derive one. The
            API route supplies the target exam's persisted ``available_until``,
            which is the approved product decision for this field.

    Returns:
        The HR-facing response, including the raw ``invitation_token``. That
        token is returned exactly once and is never persisted, logged, or carried
        on an ORM object; only its SHA-256 digest reaches the database.

    Raises:
        ExamNotFoundError: The target exam does not exist.
        CandidateIdentityConflictError: Identity details conflict or are ambiguous.
        InvalidQuestionSelectionError: The selected subset is invalid.
        InvitationTokenUnavailableError: No unique token could be allocated.
    """
    template_question_ids = _validate_template_question_ids(
        request.exam_template_question_ids
    )

    # Read-only checks happen before any write.
    exam = db.get(Exam, request.exam_id)
    if exam is None:
        raise ExamNotFoundError(f"Exam {request.exam_id} does not exist")

    template_questions = _load_and_validate_template_questions(
        db,
        exam=exam,
        template_question_ids=template_question_ids,
    )

    match = resolve_candidate(
        db,
        first_name=request.first_name,
        last_name=request.last_name,
        email=request.email,
        phone=request.phone,
    )
    candidate_reused = match.status == "reuse"

    with db.begin_nested():
        # begin_nested() rolls this savepoint back on any exception. Unrelated
        # database failures propagate unchanged with their original diagnostics.
        try:
            candidate = get_or_create_candidate(
                db,
                first_name=request.first_name,
                last_name=request.last_name,
                email=request.email,
                phone=request.phone,
            )
        except ValueError as error:
            raise CandidateIdentityConflictError(str(error)) from error

        invitation, raw_token = _persist_invitation(
            db,
            candidate_id=candidate.id,
            exam=exam,
            expires_at=expires_at,
            template_questions=template_questions,
        )

    return CandidateInvitationResponse(
        invitation_id=invitation.id,
        exam_id=exam.id,
        candidate_name=f"{candidate.first_name} {candidate.last_name}",
        email=candidate.email,
        phone=candidate.phone,
        candidate_reused=candidate_reused,
        invitation_token=raw_token,
    )
