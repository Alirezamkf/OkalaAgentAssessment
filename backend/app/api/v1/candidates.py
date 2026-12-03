"""Candidate-facing API routes.

Issue #86 exposes invitation-token validation here. Issue #91 exposes candidate
identity verification. Issue #98 exposes recording-consent submission. All token,
exam-status, link-window, expiry, and attempt-status rules stay in the Issue #85
service, all identity matching and lockout rules stay in the Issue #88 and Issue
#90 services, and the one-time consent decision stays in the Issue #97 service;
this module only adapts the HTTP request to those services and returns their
privacy-safe responses.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.schemas.candidate_consent import (
    CandidateConsentInputError,
    CandidateConsentSubmissionRequest,
    CandidateConsentSubmissionResponse,
)
from app.schemas.candidate_identity_verification import (
    CandidateIdentityInputError,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
)
from app.schemas.invitation_validation import (
    InvitationValidationRequest,
    InvitationValidationResponse,
)
from app.services.candidate_consent import (
    ConsentSubmissionStatus,
    record_candidate_consent,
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


def _invalid_consent_input() -> HTTPException:
    """Return a fresh 400 for a structurally unusable consent submission.

    Fixed detail that never echoes the token, a candidate identifier, a consent
    text, or a consent version. It is the same wording the Issue #93 contract
    tests pin, so the transport layer cannot become a second, looser contract.
    """

    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid consent submission",
    )


def _consent_not_available() -> HTTPException:
    """Return a fresh 409 for an invitation that cannot accept a new consent.

    One fixed detail covers every reason the invitation is unusable right now:
    an unknown token, an expired or not-yet-active link, a cancelled exam or
    invitation, a terminal attempt, an attempt that already started, and a
    candidate whose identity is not verified.

    Collapsing them is a privacy requirement, not laziness. Section 9 (page 12)
    requires an invalid link to produce one uniform message "without asking
    whether a candidate exists", and the identity verification route already
    treats a wrong identifier and an unusable invitation as indistinguishable.
    Separate codes here would let a caller with a guessed token learn whether the
    invitation is real, whether the exam was cancelled, and whether the candidate
    passed the identity check, which is exactly what FR-12 and section 9 forbid.

    The status is 409 rather than 403 because the request is well formed and the
    credential may well be genuine: what fails is the state of the resource, and
    the candidate's next step is to contact HR rather than to retry differently.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Consent cannot be recorded for this invitation",
    )


def _consent_failed() -> HTTPException:
    """Return a fresh 500 for a persistence failure while recording consent.

    Fixed and generic: no database, constraint, statement, or stack detail
    reaches the client, and no partial consent row survives the rollback.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Consent could not be recorded",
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


@router.post(
    "/consent",
    response_model=CandidateConsentSubmissionResponse,
    status_code=status.HTTP_200_OK,
)
def submit_recording_consent(
    request: CandidateConsentSubmissionRequest,
    db: Session = Depends(get_db),
) -> CandidateConsentSubmissionResponse:
    """Record the candidate's one-time affirmative recording consent.

    ``POST`` because the action creates a record. It is *idempotent in effect*
    but not in response: a repeat submission returns the original acceptance
    unchanged instead of creating a second row, which is what makes a retried
    request after a dropped connection safe.

    The invitation token is the only credential, so no HR authentication is
    required and none is accepted. The route owns no business rule. Section 5.2
    (page 4) fixes the order identity (step 3), consent (step 4), camera and
    screen checks (step 5), start (step 6); those rules live in the Issue #85
    service, the #96 ``identity_verified_at`` state, and the Issue #97 service,
    and this handler only asks for them and maps the answer to HTTP.

    Two outcomes are successes, and both return the same body:

    * ``Accepted``: this call created the consent row.
    * ``Already Accepted``: a row already existed and is returned unchanged,
      with its original ``accepted_at`` and its original stored version.

    The candidate-facing distinction is deliberately absent. Issue #97 keeps
    ``created`` internal because a candidate does not need to know whether their
    retry wrote the row, and revealing it would let a caller probe for a prior
    acceptance.

    Everything else is a refusal with no row written: an unusable or ineligible
    invitation, an unverified identity, and an attempt that already started. All
    three collapse into one 409 (see ``_consent_not_available``).

    This endpoint records permission to proceed to the next preflight stage and
    nothing more. It creates no ``AssessmentAttempt``, starts no timer, performs
    no camera or screen permission check, initialises no recording, and returns
    no question, answer, or score.

    Transaction ownership follows the established convention: the service flushes
    and never commits or rolls back, and this route commits once after a
    successful return. The commit is required on both success statuses, because
    the row it persists is the FR-15 evidence. Every failure path rolls back
    explicitly, so a refused or failed request cannot leave a partial consent
    record behind.
    """

    try:
        result = record_candidate_consent(db, request)
        # The service flushed but did not commit; the route owns the commit.
        db.commit()
    except CandidateConsentInputError:
        # Raised before any state is read, so nothing was written and there is
        # nothing to undo. The rollback still runs to leave the session clean.
        db.rollback()
        raise _invalid_consent_input() from None
    except SQLAlchemyError:
        # A failed commit lands here too, so the rollback discards any partially
        # applied consent row.
        db.rollback()
        raise _consent_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise

    if result.status in (
        ConsentSubmissionStatus.ACCEPTED,
        ConsentSubmissionStatus.ALREADY_ACCEPTED,
    ):
        response = result.response
        if response is None:
            # The service contract guarantees a response for both accepted
            # statuses, so this is defensive rather than reachable. It is a real
            # check and not an ``assert`` because assertions are stripped under
            # ``python -O``, which would turn a contract breach into an
            # AttributeError on ``None``.
            raise _consent_failed()
        return response

    # IDENTITY_NOT_VERIFIED, ATTEMPT_ALREADY_STARTED and UNUSABLE_INVITATION all
    # mean no consent row exists and none may be created now. The service's
    # internal status never reaches the client.
    raise _consent_not_available()
