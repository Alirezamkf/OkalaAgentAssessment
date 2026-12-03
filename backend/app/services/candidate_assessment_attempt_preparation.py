"""Issue #110: validate prerequisites and prepare one assessment attempt.

This service stops before the PRD's final assessment-start step. It may create
or reuse an AssessmentAttempt in Not Started, but it never starts the timer,
sets started_at/deadline_at, initializes recordings, or exposes questions.
Issue #120 owns the final transition after webcam and screen are both Recording.

The invitation row is locked and refreshed by Issue #85's validation service.
That lock serializes preparation requests for the same invitation on PostgreSQL;
the unique invitation constraint remains the final database-level safeguard.
The caller owns the transaction: this service flushes but never commits or rolls
back.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.candidate_consent import CandidateConsent
from app.schemas.candidate_assessment_start import (
    CandidateAssessmentStartRequest,
    validate_assessment_start_request,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import (
    TERMINAL_ATTEMPT_STATUSES,
    InvitationValidationResult,
    refresh_validation_response,
    validate_invitation_token,
)


class AttemptPreparationStatus(str, Enum):
    """Internal service outcomes; never serialize these as a public API contract."""

    PREPARED = "Prepared"
    ALREADY_PREPARED = "Already Prepared"
    RESUMED = "Resumed"
    IDENTITY_NOT_VERIFIED = "Identity Not Verified"
    CONSENT_NOT_ACCEPTED = "Consent Not Accepted"
    TERMINAL_ATTEMPT = "Terminal Attempt"
    IDENTITY_LOCKED = "Identity Locked"
    INCONSISTENT_ATTEMPT = "Inconsistent Attempt"
    UNUSABLE_INVITATION = "Unusable Invitation"


@dataclass(frozen=True)
class AttemptPreparationResult:
    """Internal result. Only the attempt and status are intended for service callers."""

    status: AttemptPreparationStatus
    attempt: AssessmentAttempt | None
    invitation: InvitationValidationResult


def _is_attempt_unique_violation(error: IntegrityError) -> bool:
    """Recognize only the one-attempt-per-invitation constraint."""

    original = error.orig
    diagnostic = getattr(original, "diag", None)
    if getattr(diagnostic, "constraint_name", None) == "uq_assessment_attempts_invitation_id":
        return True
    message = str(original).lower()
    return (
        "unique constraint failed: assessment_attempts.exam_invitation_id" in message
        or "uq_assessment_attempts_invitation_id" in message
    )


def _existing_attempt(db: Session, invitation_id: int) -> AssessmentAttempt | None:
    return db.scalar(
        select(AssessmentAttempt).where(
            AssessmentAttempt.exam_invitation_id == invitation_id
        )
    )


def prepare_candidate_assessment_attempt(
    db: Session,
    request: CandidateAssessmentStartRequest,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> AttemptPreparationResult:
    """Prepare or reuse an invitation's single Not Started attempt.

    The token is validated before any lookup. Invitation, exam, candidate and
    existing attempt are resolved through the established Issue #85 service,
    with the invitation row locked and refreshed for the duration of the caller's
    transaction.

    A currently In Progress attempt is returned unchanged for re-entry. A new
    attempt is created only for an eligible, published exam inside its link
    window, after successful identity verification and one positive consent row.
    The new row is Not Started with no start timestamp or deadline.

    This function never commits or rolls back the caller-owned transaction.
    """
    token = validate_assessment_start_request(request)
    validation = validate_invitation_token(
        db,
        token,
        now_fn=now_fn,
        for_update=True,
    )

    invitation = validation.invitation
    if invitation is None:
        return AttemptPreparationResult(
            AttemptPreparationStatus.UNUSABLE_INVITATION, None, validation
        )

    attempt = validation.attempt

    # Re-entry is governed by the existing attempt's server deadline, not by
    # the invitation's original start window. Issue #85 already distinguishes
    # a live In Progress attempt from an expired or terminal one.
    if validation.outcome is InvitationValidationOutcome.IN_PROGRESS:
        return AttemptPreparationResult(
            AttemptPreparationStatus.RESUMED, attempt, validation
        )

    if attempt is not None and attempt.status in TERMINAL_ATTEMPT_STATUSES:
        return AttemptPreparationResult(
            AttemptPreparationStatus.TERMINAL_ATTEMPT, attempt, validation
        )

    if validation.outcome is not InvitationValidationOutcome.ELIGIBLE:
        return AttemptPreparationResult(
            AttemptPreparationStatus.UNUSABLE_INVITATION, attempt, validation
        )

    # A later run of failed identity checks can lock an invitation even after
    # an earlier successful verification. FR-11 still blocks a new start while
    # that server-side lock is active; it does not invalidate an already-running
    # attempt (handled above).
    now = (now_fn or (lambda: datetime.now(timezone.utc)))()
    if now.tzinfo is None or now.utcoffset() is None:
        now = now.replace(tzinfo=timezone.utc)
    locked_until = invitation.identity_locked_until
    if locked_until is not None:
        if locked_until.tzinfo is None or locked_until.utcoffset() is None:
            locked_until = locked_until.replace(tzinfo=timezone.utc)
        if now < locked_until:
            return AttemptPreparationResult(
                AttemptPreparationStatus.IDENTITY_LOCKED, attempt, validation
            )

    # Identity must be a persisted successful verification for this invitation.
    if invitation.identity_verified_at is None:
        return AttemptPreparationResult(
            AttemptPreparationStatus.IDENTITY_NOT_VERIFIED, attempt, validation
        )

    # One positive CandidateConsent row covers both webcam and screen. The
    # wording/version is not needed here; existence is the accepted decision.
    consent_exists = db.scalar(
        select(CandidateConsent.id).where(
            CandidateConsent.exam_invitation_id == invitation.id
        )
    )
    if consent_exists is None:
        return AttemptPreparationResult(
            AttemptPreparationStatus.CONSENT_NOT_ACCEPTED, attempt, validation
        )

    if attempt is not None:
        # An existing Not Started attempt is reused without touching its start
        # timestamp or its identity. Issue #110 section 4 allows one exception:
        # a provisional deadline left behind by an earlier preparation is
        # obsolete, because a Not Started attempt has no clock at all, and it is
        # cleared so the row cannot later be mistaken for a started attempt.
        if attempt.status is AttemptStatus.NOT_STARTED:
            # A Not Started row that already carries a start timestamp is an
            # unexplained lifecycle inconsistency. Repairing it silently would
            # erase evidence of a broken transition, so preparation fails closed
            # and the caller sees the persisted state instead of a guess.
            if attempt.started_at is not None:
                return AttemptPreparationResult(
                    AttemptPreparationStatus.INCONSISTENT_ATTEMPT, attempt, validation
                )
            if attempt.deadline_at is not None:
                attempt.deadline_at = None
                db.flush()
                # ``validation.response`` was built before this clear, so it
                # still carries the obsolete deadline. Rebuild it from the
                # flushed row so the response and the database agree.
                validation = refresh_validation_response(validation)
            return AttemptPreparationResult(
                AttemptPreparationStatus.ALREADY_PREPARED, attempt, validation
            )
        # Defensive fail-closed guard for any future/unknown lifecycle value.
        return AttemptPreparationResult(
            AttemptPreparationStatus.UNUSABLE_INVITATION, attempt, validation
        )

    # The attempt is deliberately not started here. Issue #120 will set both
    # timestamps and transition the row only after both recording sources are
    # persisted as Recording.
    attempt = AssessmentAttempt(
        exam_id=invitation.exam_id,
        candidate_id=invitation.candidate_id,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
    )

    try:
        # The savepoint keeps a uniqueness race from poisoning the caller's
        # transaction. PostgreSQL requests serialize on the invitation lock;
        # this constraint remains a defensive guarantee for other dialects.
        with db.begin_nested():
            db.add(attempt)
            db.flush()
    except IntegrityError as error:
        if not _is_attempt_unique_violation(error):
            raise
        winner = _existing_attempt(db, invitation.id)
        if winner is None:
            raise
        if winner.status is AttemptStatus.NOT_STARTED:
            return AttemptPreparationResult(
                AttemptPreparationStatus.ALREADY_PREPARED, winner, validation
            )
        if winner.status is AttemptStatus.IN_PROGRESS:
            return AttemptPreparationResult(
                AttemptPreparationStatus.RESUMED, winner, validation
            )
        return AttemptPreparationResult(
            AttemptPreparationStatus.TERMINAL_ATTEMPT, winner, validation
        )

    return AttemptPreparationResult(
        AttemptPreparationStatus.PREPARED, attempt, validation
    )
