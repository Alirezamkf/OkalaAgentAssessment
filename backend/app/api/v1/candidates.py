"""Candidate-facing API routes.

Issue #86 exposes invitation-token validation here. Issue #91 exposes candidate
identity verification. All token, exam-status, link-window, expiry, and
attempt-status rules stay in the Issue #85 service, and all identity matching
and lockout rules stay in the Issue #88 and Issue #90 services; this module only
adapts the HTTP request to those services and returns their privacy-safe
responses.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.schemas.candidate_identity_verification import (
    CandidateIdentityInputError,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
)
from app.schemas.invitation_validation import (
    InvitationValidationRequest,
    InvitationValidationResponse,
)
from app.services.candidate_identity_lockout import (
    verify_candidate_identity_with_lockout,
)
from app.services.invitation_validation import validate_invitation_token

router = APIRouter(prefix="/api/v1/candidates", tags=["candidates"])


def _invalid_identity_input() -> HTTPException:
    """Return a fresh 400 for structurally unusable verification input.

    Fixed detail, and the same wording the Issue #87 contract tests pin. It never
    echoes the token, an email, a phone number, or a candidate identifier, so the
    response cannot be used to confirm what was submitted.
    """

    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid identity verification input",
    )


def _identity_verification_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure during verification.

    Fixed and generic: nothing about the database, the statement, the driver, or
    the stack reaches the client.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Identity verification could not be completed",
    )


@router.post("/invitations/validate", response_model=InvitationValidationResponse)
def validate_invitation(
    request: InvitationValidationRequest,
    db: Session = Depends(get_db),
) -> InvitationValidationResponse:
    """Validate an invitation bearer token without starting an attempt.

    Every validation outcome, including invalid tokens, is returned as a 200
    with the service's safe response. Malformed request bodies are rejected by
    FastAPI with 422 before this handler runs. The raw token is never logged.
    """
    return validate_invitation_token(db, request.token).response


@router.post(
    "/identity-verification",
    response_model=CandidateIdentityVerificationResponse,
    status_code=status.HTTP_200_OK,
)
def verify_identity(
    request: CandidateIdentityVerificationRequest,
    db: Session = Depends(get_db),
) -> CandidateIdentityVerificationResponse:
    """Verify a candidate's identity for the invitation they presented.

    ``POST`` is the method for this action because it is not idempotent: a failed
    attempt consumes one of the five guesses FR-11 allows before the link locks,
    so repeating the same request can change the outcome.

    The route owns no business rule. The invitation token is the only credential:
    it resolves the invitation, and through the invitation's own candidate
    foreign key the global Candidate. No candidate id, ``candidate_code``, or exam
    id is accepted, and the request contract rejects unknown fields, so identity
    verification cannot be redirected to another candidate by supplying one.

    Every outcome the PRD permits is a 200 carrying the single generic
    ``outcome`` field:

    * ``Verified`` when every identifier HR registered matched.
    * ``Mismatch`` for a wrong identifier, an invalid or unusable invitation, and
      an active lockout. These are deliberately indistinguishable, so the
      response cannot reveal which contact field was wrong (FR-12), whether a
      candidate exists behind the token (section 9), or that a lock is in effect.

    The lockout fields on the service result are internal and are never
    serialized: the response model has one field and no place to put them.

    This endpoint only verifies identity. It creates no assessment attempt, starts
    or resumes nothing, collects no consent, performs no camera or screen check,
    sends no message, and records no successful-verification timestamp (that is
    Issue #96).

    Transaction ownership follows the established convention: the service flushes
    and never commits, and this route commits once after a successful return. The
    commit is required even for ``Mismatch``, because the incremented failure
    counter and any lock expiry are the state FR-11 depends on. Every failure path
    rolls back explicitly, so a rejected request cannot leave a half-applied
    counter.
    """

    try:
        result = verify_candidate_identity_with_lockout(db, request)
        # The service flushed but did not commit; the route owns the commit.
        # This persists the failure counter or the reset, not just the response.
        db.commit()
    except CandidateIdentityInputError:
        # Raised before any state is read, so no failed attempt was consumed.
        db.rollback()
        raise _invalid_identity_input() from None
    except SQLAlchemyError:
        # A failed commit lands here too, so the rollback discards any partially
        # applied counter or lock.
        db.rollback()
        raise _identity_verification_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise

    # Only the generic outcome crosses the boundary. ``result.is_locked``,
    # ``result.locked_until`` and ``result.failed_attempts`` stay internal.
    return result.response
