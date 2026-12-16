"""Candidate-facing API routes.

Issue #86 exposes invitation-token validation here. Issue #91 exposes candidate
identity verification. Issue #98 exposes recording-consent submission. Issue #125
exposes retrieval of the attempt's persisted current question. Issue #129 exposes
candidate answer auto-save. Issue #134 exposes the candidate's explicit final
submission. Issue #149 exposes the read-only pre-submission review counts. All
token, exam-status, link-window, expiry, and attempt-status rules
stay in the Issue #85 service, all identity matching and lockout rules stay in the
Issue #88 and Issue #90 services, the one-time consent decision stays in the
Issue #97 service, the position-based question read stays in the Issue #124
service, every answer-save rule (current question, option membership,
terminal-state refusal, active-interruption refusal, persistence) stays in the
Issue #128 service, and every submission rule (attempt resolution, eligibility,
the `In Progress` -> `Submitted` transition, the server completion instant, and
the unanswered count) stays in the Issue #133 service; this module only adapts the
HTTP request to those services and returns their privacy-safe responses.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.schemas.candidate_answer_auto_save import (
    CandidateAnswerAutoSaveInputError,
    CandidateAnswerAutoSaveRequest,
    validate_candidate_answer_auto_save_request,
)
from app.schemas.candidate_answer_submission import CandidateAnswerSubmissionResponse
from app.schemas.candidate_assessment_submission import (
    CandidateAssessmentSubmissionResponse,
)
from app.schemas.candidate_pre_submission_review import (
    CandidatePreSubmissionReviewResponse,
)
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
from app.schemas.candidate_question import CandidateQuestion
from app.schemas.candidate_next_question import CandidateNextQuestionResponse
from app.schemas.invitation_validation import (
    CandidateSessionRequest,
    InvitationValidationOutcome,
    InvitationValidationRequest,
    InvitationValidationResponse,
)
from app.services.candidate_reentry import require_active_session, SessionClaimedError
from app.services.candidate_consent import (
    ConsentSubmissionStatus,
    record_candidate_consent,
)
from app.services.candidate_answer_auto_save import (
    CandidateAnswerAutoSaveError,
    save_candidate_answer,
)
from app.services.candidate_current_question_retrieval import (
    CandidateQuestionRetrievalError,
    get_candidate_current_question,
)
from app.services.candidate_assessment_submission import (
    AttemptExpiredError,
    InconsistentSubmissionStateError,
    SubmissionNotAllowedError,
)
from app.services.assessment_submission_scoring_orchestration import (
    AttemptResolutionError,
    ScoreCalculationFailedError,
    submit_and_score_assessment,
)
from app.services.candidate_pre_submission_review import (
    CandidatePreSubmissionReviewError,
    get_candidate_pre_submission_review,
)
from app.services.candidate_next_question_navigation import (
    CandidateNavigationError,
    navigate_to_next_question,
)
from app.services.candidate_identity_lockout import (
    verify_candidate_identity_with_lockout,
)
from app.services.invitation_validation import validate_invitation_token

logger = logging.getLogger(__name__)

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


def _current_question_not_available() -> HTTPException:
    """Return a fresh 409 when no current question may be delivered.

    One fixed detail covers every reason the attempt has nothing to show right
    now: an unknown token, a cancelled exam or invitation, an attempt that has
    not started or has already reached a terminal state, an attempt whose
    persisted current position is missing or not a positive position, and a
    persisted question order that does not cover that position.

    Two eligibility rules belong to the not-yet-started path only, and the
    wording above is careful about that. The invitation's own link window and an
    active identity lockout both gate whether a candidate may *start*: Issue #85
    evaluates them after the attempt branch, so they never decide the fate of an
    attempt that is already running. An ``In Progress`` attempt is governed by
    its own server-controlled deadline instead (section 5.3), which is why a
    candidate can resume a started attempt after the original link window has
    closed and why an identity lockout does not cut a live attempt short. Such an
    attempt is still refused here if an authoritative rule rejects it, such as
    exam or invitation cancellation, a terminal status, a missing or
    non-positive persisted position, or a deadline that has passed.

    Collapsing these into one detail is the same privacy requirement the consent
    route documents. Section 9 (page 12) requires an invalid link to produce one
    uniform message "without asking whether a candidate exists", and FR-12 keeps
    the identity route's refusals indistinguishable. Separate codes here would
    let a caller with a guessed token learn whether the invitation is real,
    whether the exam was cancelled, whether the candidate passed the identity
    check, and whether a running attempt has already advanced past its first
    question.

    409 rather than 403 for the same reason as the consent route: the request is
    well formed and the credential may well be genuine, and what fails is the
    state of the resource. The candidate's next step is to reload or contact HR,
    not to retry differently.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Current question is not available for this invitation",
    )


def _current_question_failed() -> HTTPException:
    """Return a fresh 500 for an unexpected failure while reading the question.

    Fixed and generic: no database, statement, driver, or stack detail reaches
    the client, and nothing about the attempt, the invitation, or the exam is
    echoed back.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Current question could not be retrieved",
    )


def _invalid_answer_input() -> HTTPException:
    """Return a fresh 400 for a structurally unusable answer submission.

    Fixed detail that never echoes the token, an option identifier, question or
    option text, or a correctness flag. It is the same wording the Issue #129
    contract tests pin, so the transport layer cannot become a second, looser
    contract.
    """

    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Invalid answer submission",
    )


def _answer_not_writable() -> HTTPException:
    """Return a fresh 409 when the attempt cannot accept an answer right now.

    One fixed detail covers every reason the write is refused: an unknown,
    expired, out-of-window, cancelled, or not-yet-started invitation; an attempt
    that has not started or has already reached a terminal state; an attempt
    paused by an active webcam or screen-sharing recording interruption; an
    attempt whose persisted current position is missing; a persisted order that
    does not cover that position; and an option that is not an option of the
    current question.

    Collapsing them is the privacy requirement the consent and current-question
    routes already document. Section 9 (page 12) requires an invalid link to
    produce one uniform message "without asking whether a candidate exists", and
    FR-12 keeps the identity route's refusals indistinguishable. Separate codes
    here would let a caller with a guessed token learn whether the invitation is
    real, whether the exam was cancelled, whether the attempt already ended, and
    whether an option identifier exists at all.

    The active-interruption refusal is deliberately *not* distinguished from a
    terminal one. Issue #128 raises the same ``AnswerNotWritableError`` for both,
    because both are lifecycle refusals with the same effect: nothing is written
    and an existing answer is left as it was. Telling them apart here would mean
    either splitting a merged service's exception contract or re-deriving
    interruption state in the route, and the second is exactly the duplicated
    business logic this route must not contain. The candidate's interruption
    state already has its own surface (Issue #117's recording-session route).

    409 rather than 403 for the same reason as the sibling routes: the request is
    well formed and the credential may well be genuine, and what fails is the
    state of the resource. The candidate's next step is to wait for recovery,
    reload, or contact HR, not to retry differently.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Answer cannot be saved for this invitation",
    )


def _answer_save_failed() -> HTTPException:
    """Return a fresh 500 for an unexpected failure while saving an answer.

    Fixed and generic: no database, constraint, statement, driver, or stack
    detail reaches the client, and nothing about the attempt, the invitation, the
    question, or the selection is echoed back.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Answer could not be saved",
    )


def _next_question_not_available() -> HTTPException:
    """Return a fresh 409 when the attempt cannot advance right now.

    One fixed detail covers every reason a navigation is refused: an unknown,
    expired, out-of-window, cancelled, or not-yet-started invitation; an attempt
    that has not started or has already reached a terminal state; an attempt
    paused by an active webcam or screen-sharing recording interruption; an
    attempt whose persisted current position is missing or not a positive
    position; a persisted order that does not cover the current position; an
    attempt already sitting on its final question; and a concurrent request that
    advanced the attempt first.

    Collapsing them is the privacy requirement the consent, current-question, and
    answer routes already document. Section 9 (page 12) requires an invalid link
    to produce one uniform message "without asking whether a candidate exists",
    and FR-12 keeps the identity route's refusals indistinguishable. Separate
    codes here would let a caller with a guessed token learn whether the
    invitation is real, whether the exam was cancelled, whether the attempt
    already ended, and whether a running attempt has reached its last question.

    The final-question refusal is deliberately *not* distinguished from a
    terminal or interrupted one. Issue #130 raises ``NextQuestionUnavailableError``
    for it, and it is the same kind of outcome: nothing is written, the position
    does not move, and the attempt's status is untouched. Reaching the last
    question never submits the attempt (FR-07, FR-22), so a candidate who is
    already there gets the same refusal as one whose attempt has ended, and the
    client's own ``is_final`` from the previous response is what tells them they
    are at the end.

    The active-interruption refusal is likewise not distinguished, for the reason
    the answer route documents: telling it apart would mean either splitting a
    merged service's exception contract or re-deriving interruption state in the
    route, and the second is exactly the duplicated business logic this route
    must not contain. The candidate's interruption state already has its own
    surface (Issue #117's recording-session route).

    409 rather than 403 for the same reason as the sibling routes: the request is
    well formed and the credential may well be genuine, and what fails is the
    state of the resource. The candidate's next step is to wait for recovery,
    reload, or contact HR, not to retry differently.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Next question is not available for this invitation",
    )


def _next_question_failed() -> HTTPException:
    """Return a fresh 500 for an unexpected failure while navigating.

    Fixed and generic: no database, constraint, statement, driver, or stack
    detail reaches the client, and nothing about the attempt, the invitation, the
    question, or the position is echoed back.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Next question could not be retrieved",
    )


def _submission_not_allowed() -> HTTPException:
    """Return a fresh 409 when the attempt cannot be submitted right now.

    One fixed detail covers every ordinary refusal: an unusable nonblank token, an
    invitation with no attempt, an attempt that has not started, an attempt already
    in a terminal state other than ``Submitted``, and an attempt whose own deadline
    has passed while it is still ``In Progress``.

    A blank or whitespace-only token is *not* in this list, and never reaches this
    helper. ``InvitationValidationRequest.token`` carries its own non-blank
    validator, so ``""`` and ``"   "`` are refused by request validation with a
    422 before the handler runs. The 409 here is for a token that is well formed
    as input but names nothing usable: an unknown digest, an over-long value, or a
    value containing whitespace or control characters, all of which
    ``validate_invitation_token`` rejects as unusable. The two outcomes are
    therefore different by construction, not by wording.

    Collapsing the ordinary refusals is the privacy requirement the consent,
    current-question, answer, and next-question routes already document. Section 9
    (page 12) requires an invalid link to produce one uniform message "without
    asking whether a candidate exists", and FR-12 keeps the identity route's
    refusals indistinguishable. Separate codes here would let a caller with a
    guessed token learn whether the invitation is real, whether the exam was
    cancelled, whether the attempt ever started, and whether it has already ended.

    The expired case is deliberately *not* distinguished from the others. Issue
    #133 raises ``AttemptExpiredError`` for an ``In Progress`` attempt past its
    deadline, and it is the same kind of outcome from the candidate's side:
    nothing is written, the attempt keeps its status, and the timeout transition
    belongs to its own issue. Telling them apart here would also confirm that a
    guessed token names a live attempt that has merely run out of time.

    409 rather than 403 for the same reason as the sibling routes: the request is
    well formed and the credential may well be genuine, and what fails is the
    state of the resource. The candidate's next step is to contact HR, not to
    retry differently.

    ``InconsistentSubmissionStateError`` is deliberately absent: a corrupt stored
    row is not a refusal, and it is mapped to the generic 500 instead.
    """

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Assessment cannot be submitted for this invitation",
    )


def _submission_failed() -> HTTPException:
    """Return a fresh 500 for a failure that is not an ordinary refusal.

    Two distinct causes share this response, and neither one's detail is exposed:

    * a persistence failure, including a failed commit;
    * ``InconsistentSubmissionStateError``, which Issue #133 raises when the
      stored rows contradict each other: the attempt does not belong to the
      resolved invitation, or it is already ``Submitted`` without a
      ``completed_at``. That is a corrupt state rather than a candidate-facing
      refusal, so it must not be reported as a 409 the candidate could act on.

    Fixed and generic: no database, constraint, statement, driver, or stack
    detail reaches the client, and nothing about the attempt, the invitation, the
    exam, the answers, or the unanswered count is echoed back. The two causes are
    indistinguishable in the response on purpose, so a caller cannot use the
    status code to probe for internal inconsistency.
    """

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Assessment submission could not be completed",
    )


def _pre_submission_review_not_available() -> HTTPException:
    """Return one generic 409 for every unavailable candidate review."""

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Pre-submission review is not available for this invitation",
    )


def _pre_submission_review_failed() -> HTTPException:
    """Return a fixed 500 without persistence or invitation details."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Pre-submission review could not be retrieved",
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
    response_model_exclude_none=True,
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

    Every outcome the PRD permits is a 200 carrying the ``outcome`` field:

    * ``Verified`` when any one registered contact identifier matched and every
      identifier the candidate submitted agrees with the record. A candidate who
      has both email and phone on record may sign in with either one alone.
    * ``Mismatch`` for a wrong identifier or an invalid or unusable invitation.
      These are deliberately indistinguishable, so the response cannot reveal
      which contact field was wrong (FR-12) or whether a candidate exists behind
      the token (section 9).
    * ``Locked`` while the FR-11 fifteen-minute lockout is active, with
      ``retry_after_seconds`` measured on the server clock. It is distinguishable
      from ``Mismatch`` so the Frontend can show the lock guidance and stop
      accepting submissions, and it still says nothing about which identifier was
      wrong or how many attempts were made.

    The internal lockout fields on the service result (``is_locked``,
    ``locked_until``, ``failed_attempts``) are never serialized: the response
    model carries only the outcome and the remaining duration.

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

    # Only the outcome and, for a lock, the remaining duration cross the
    # boundary. ``result.is_locked``, ``result.locked_until`` and
    # ``result.failed_attempts`` stay internal.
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


@router.post(
    "/current-question",
    response_model=CandidateQuestion,
    status_code=status.HTTP_200_OK,
)
def get_current_question(
    request: CandidateSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateQuestion:
    """Return the question at the attempt's persisted current position.

    ``POST`` rather than ``GET`` for two reasons. The invitation bearer token is
    the credential, and a credential does not belong in a URL, where it lands in
    browser history, proxy logs, and ``Referer`` headers. And the established
    candidate contract for every token-bearing route in this module
    (``/invitations/validate``, ``/identity-verification``, ``/consent``) is a
    JSON body carrying ``token``; reusing ``InvitationValidationRequest`` keeps
    that one contract instead of inventing a second way to present the same
    credential.

    The request body is exactly ``{"token": ...}``. ``InvitationValidationRequest``
    is a ``StrictModel`` with ``extra="forbid"``, so a candidate-supplied
    ``position``, ``attempt_id``, ``candidate_id``, or ``exam_id`` is rejected
    with 422 before this handler runs. That is the mechanical reason a client
    cannot steer question selection: there is no field to put a position in.

    The position is read from ``AssessmentAttempt.current_question_position`` and
    nowhere else. Issue #126 makes that column the authoritative cursor for a
    running attempt and writes it as ``1`` in the same flush that activates the
    attempt. This endpoint never defaults it, never derives it from a count, and
    never computes, increments, decrements, or resets it: advancing is the Next
    Question flow's job (#130/#131), and a read that moved the cursor would let a
    candidate walk the whole exam by re-requesting.

    Resolution order is the one the PRD fixes. The invitation token is validated
    first (Issue #85), and only a result whose outcome is exactly ``IN_PROGRESS``
    is accepted. That single check already carries the whole lifecycle gate:
    ``IN_PROGRESS`` is returned only for a running attempt whose own server
    deadline is still ahead, so an expired, cancelled, terminal, not-started, or
    locked-out invitation can never reach the attempt read. The attempt is then
    taken from the validated result, never from the request.

    A missing or non-positive persisted position is refused rather than repaired.
    Issue #126 states why: an ``In Progress`` row without a positive position
    cannot have delivered its first question, so choosing one here would be a
    guess about what the candidate has already answered. Position ``1`` is
    therefore never substituted for a NULL, a zero, or a negative value.

    Everything after that is Issue #124's read: it re-checks the attempt status,
    resolves the invitation and exam from the attempt, requires the persisted
    order row at that position, and maps the invitation's own snapshot onto
    ``CandidateQuestion`` through an explicit allowlist. The response includes
    only the saved selected-option id for this same attempt and question so the
    candidate can resume; no score, correctness flag, answer key, template
    metadata, or identifier of the invitation, candidate, exam, or attempt is
    representable in that schema.

    Read-only. The service takes no lock, writes nothing, and flushes nothing, so
    this route does not commit: there is no state to persist, and a re-entry while
    the attempt remains ``In Progress`` returns the same persisted question. The
    rollback on every failure path only discards the read transaction.

    The raw token is never logged. The one log line below carries the attempt id
    and the position, both server-resolved, and no part of the credential.
    """

    try:
        validation = validate_invitation_token(db, request.token, for_update=True)
        attempt = validation.attempt

        # Exactly one outcome permits delivery. ``IN_PROGRESS`` is the only
        # value Issue #85 returns for a running attempt inside its deadline, so
        # this rejects every other lifecycle state without a second, looser
        # check that could drift from the service's rules.
        if (
            validation.outcome is not InvitationValidationOutcome.IN_PROGRESS
            or attempt is None
            or attempt.status is not AttemptStatus.IN_PROGRESS
        ):
            db.rollback()
            raise _current_question_not_available()
        require_active_session(db, attempt.id, request.session_id, request.session_generation)

        position = attempt.current_question_position

        # No fallback to 1, and no arithmetic. A NULL, zero, or negative value
        # is a corrupt running row, not a first question. ``isinstance`` also
        # rejects a bool, which is an ``int`` subclass and never a position.
        if not isinstance(position, int) or isinstance(position, bool) or position < 1:
            db.rollback()
            raise _current_question_not_available()

        question = get_candidate_current_question(db, attempt.id, position)
        logger.info(
            "candidate_current_question_served attempt_id=%s position=%s",
            attempt.id,
            position,
        )
        return question

    except SessionClaimedError:
        db.rollback()
        raise _current_question_not_available() from None
    except HTTPException:
        raise
    except CandidateQuestionRetrievalError:
        # Every refusal from Issue #124 (a status that changed under us, an
        # inconsistent attempt/invitation/exam triple, a position with no
        # persisted order row, an order row naming another invitation's question) is
        # mapped to the same generic 409. The specific reason stays in the
        # service's own log line and never reaches the candidate.
        db.rollback()
        raise _current_question_not_available() from None
    except SQLAlchemyError:
        db.rollback()
        raise _current_question_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise


@router.post(
    "/answer",
    response_model=CandidateAnswerSubmissionResponse,
    status_code=status.HTTP_200_OK,
)
def save_answer(
    request: CandidateAnswerAutoSaveRequest,
    db: Session = Depends(get_db),
) -> CandidateAnswerSubmissionResponse:
    """Save, update, or clear the candidate's answer for the current question.

    ``POST`` because the action writes. It is *idempotent in effect* but not in
    response: repeating the same selection updates the one stored row rather than
    creating a second, and each accepted write returns the server instant it was
    stored at, which is what makes a retried request after a dropped connection
    safe (NFR-04).

    The invitation bearer token is the only credential, so no HR authentication
    is required and none is accepted. The body is exactly ``{"token": ...,
    "answer": {...}}``: ``CandidateAnswerAutoSaveRequest`` is a ``StrictModel``
    with ``extra="forbid"`` at both levels, so a candidate-supplied
    ``attempt_id``, ``exam_question_id``, ``position``, ``candidate_id``,
    ``is_correct``, or ``score`` is rejected with 422 before this handler runs.
    That is the mechanical reason a client cannot steer the write: there is no
    field to put a target in.

    This route owns no business rule. Issue #128's ``save_candidate_answer`` is
    the entire decision, and it is called with the parsed #127 submission
    unchanged:

    * it validates the token under lock (Issue #85) and requires the resolved
      attempt to be ``In Progress``, which refuses every terminal state (FR-22);
    * it refuses a write while a webcam or screen-sharing recording interruption
      is open, using Issue #140's read-only interruption state, which is the
      in-budget window FR-23 says must stop accepting new answers while the status
      is still ``In Progress``. An open Internet connectivity event is not a gate:
      a request that reached this handler proves the client is connected again
      (Issue #313);
    * it reads ``AssessmentAttempt.current_question_position`` and the attempt's
      own ``AttemptQuestionOrder`` row at that position, so the question is the
      one the server assigned and never one the caller named (FR-06);
    * it refuses an option that is not an option of that exact question, which
      makes a foreign question's option, another invitation's option, and a reusable
      bank identifier indistinguishable from a missing row;
    * it writes exactly one ``CandidateAnswer`` row, stamped from the server
      clock (FR-26), and never advances the position.

    Nothing about the current question, the interruption budget, or the attempt
    lifecycle is re-derived here. A second check in this handler would be a
    looser copy that could drift from the service's rules, which is precisely
    what the merged contracts forbid.

    The response is Issue #127's contract unchanged: the stored snapshot option
    identifier (``null`` after a clear) and the timezone-aware server instant. No
    correctness flag, answer key, score, question text, option text, question
    identifier, attempt identifier, or invitation token is representable in it,
    so a successful save confirms persistence without disclosing anything FR-03,
    FR-13, or DD-19 keeps from the candidate.

    Transaction ownership follows the established convention: the service flushes
    and never commits, rolls back, or begins, and this route commits once after a
    successful return. The commit is required, because the flushed row *is* the
    FR-19 evidence and a response that confirmed a save the database never
    accepted would be a lie. Every failure path rolls back explicitly, so a
    refused or failed request cannot leave a partial answer row behind.

    The raw token is never logged. The one log line below records only whether the
    answer was cleared, as a boolean derived from the stored selection, and carries
    no part of the credential, no option identifier, and no question or option text
    (NFR-08).
    """

    try:
        token = validate_candidate_answer_auto_save_request(request)
        validation = validate_invitation_token(db, token, for_update=True)
        if validation.attempt is None:
            raise _answer_not_writable()
        require_active_session(db, validation.attempt.id, request.session_id, request.session_generation)
        response = save_candidate_answer(db, token, request.answer)
        # The service flushed but did not commit; the route owns the commit.
        # This persists the answer row the response is confirming.
        db.commit()
    except SessionClaimedError:
        db.rollback()
        raise _answer_not_writable() from None
    except CandidateAnswerAutoSaveInputError:
        # Raised before any state is read, so no answer was written and no
        # attempt was touched. The rollback still runs to leave the session clean.
        db.rollback()
        raise _invalid_answer_input() from None
    except CandidateAnswerAutoSaveError:
        # Every refusal from Issue #128 (an invitation that does not resolve to
        # an In Progress attempt, an active interruption, a missing or unusable
        # current position, an order row that does not cover it, an option that
        # is not the current question's) is mapped to the same generic 409. The
        # specific reason stays in the service's own log line and never reaches
        # the candidate.
        db.rollback()
        raise _answer_not_writable() from None
    except SQLAlchemyError:
        # A failed commit lands here too, so the rollback discards any partially
        # applied answer row.
        db.rollback()
        raise _answer_save_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise

    logger.info(
        "candidate_answer_saved_via_api cleared=%s",
        response.selected_option_id is None,
    )
    return response


@router.post(
    "/pre-submission-review",
    response_model=CandidatePreSubmissionReviewResponse,
    status_code=status.HTTP_200_OK,
)
def get_pre_submission_review(
    request: CandidateSessionRequest,
    db: Session = Depends(get_db),
) -> CandidatePreSubmissionReviewResponse:
    """Return the counts for the attempt resolved by the invitation token.

    The strict request envelope accepts only the bearer token. Issue #85 resolves
    the corresponding invitation and applies invitation, exam, and deadline
    eligibility. The Issue #148 service then rechecks that the resolved attempt
    exists and is In Progress before calculating counts from persisted order and
    answer rows. This route performs no write and does not manage the transaction.

    Every unavailable or invalid attempt maps to the same fixed 409. Persistence
    failures map to a fixed 500. Neither response nor route logging contains the
    token, identifiers, answers, scores, question content, or HR-only data.
    """

    try:
        validation = validate_invitation_token(db, request.token, for_update=True)
        if (
            validation.outcome is not InvitationValidationOutcome.IN_PROGRESS
            or validation.attempt is None
            or validation.invitation is None
        ):
            raise _pre_submission_review_not_available()
        require_active_session(db, validation.attempt.id, request.session_id, request.session_generation)

        review = get_candidate_pre_submission_review(
            db,
            validation.attempt.id,
            validation.invitation.id,
        )
    except SessionClaimedError:
        db.rollback()
        raise _pre_submission_review_not_available() from None
    except HTTPException:
        raise
    except CandidatePreSubmissionReviewError:
        raise _pre_submission_review_not_available() from None
    except SQLAlchemyError:
        raise _pre_submission_review_failed() from None

    return CandidatePreSubmissionReviewResponse(
        total_questions=review.total_questions,
        answered_questions=review.answered_questions,
        unanswered_questions=review.unanswered_questions,
    )


@router.post(
    "/next-question",
    response_model=CandidateNextQuestionResponse,
    status_code=status.HTTP_200_OK,
)
def navigate_to_next_question_endpoint(
    request: CandidateSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateNextQuestionResponse:
    """Advance the attempt one question and return the question now current.

    ``POST`` because the action writes. It is not idempotent and does not pretend
    to be: each accepted request advances the persisted position by exactly one,
    so a candidate who presses Next twice moves two questions. Issue #131 does not
    require sequential idempotency, and inventing it here would mean either a
    stored request identifier or a client-supplied position, both of which the
    contract forbids.

    The invitation bearer token is the only credential, so no HR authentication
    is required and none is accepted. The body is exactly ``{"token": ...}``:
    ``InvitationValidationRequest`` is a ``StrictModel`` with ``extra="forbid"``,
    so a candidate-supplied ``position``, ``attempt_id``, ``candidate_id``,
    ``exam_id``, or ``question_id`` is rejected with 422 before this handler
    runs. That is the mechanical reason a client cannot steer navigation: there
    is no field to put a target in.

    This route owns no business rule. Issue #130's ``navigate_to_next_question``
    is the entire navigation decision, and Issue #124's
    ``get_candidate_current_question`` is the entire read:

    * it validates the token under lock (Issue #85) and requires the resolved
      attempt to be ``In Progress``, which refuses every terminal state (FR-22);
    * it refuses to advance while a webcam or screen-sharing recording
      interruption is open, using Issue #140's read-only interruption state, which
      is the in-budget window FR-23 says must stop accepting new answers while the
      status is still ``In Progress``. An open Internet connectivity event is not a
      gate: a request that reached this handler proves the client is connected
      again (Issue #313);
    * it advances the persisted ``current_question_position`` by exactly one,
      through a compare-and-swap against the position captured before its locks,
      so two concurrent requests cannot both advance and no request can skip a
      question (FR-05, FR-06);
    * it refuses to advance past the last position in the attempt's own
      ``AttemptQuestionOrder``, and never submits the attempt when it gets there
      (FR-07, FR-22);
    * it writes no ``CandidateAnswer`` row, so an existing answer is preserved
      exactly as it was (FR-19);
    * the retrieval then reads the question at the *newly persisted* position
      through the persisted order, and maps the invitation's own snapshot onto
      ``CandidateQuestion`` through an explicit allowlist.

    Nothing about the current question, the interruption budget, the attempt
    lifecycle, or the question order is re-derived here. A second check in this
    handler would be a looser copy that could drift from the service's rules,
    which is precisely what the merged contracts forbid. The route does not read
    ``AssessmentAttempt`` at all: the attempt id and the position both come from
    the navigation result, which is the only authority for where the candidate
    now is.

    The response is the approved envelope: the newly persisted ``position``,
    ``is_final`` for the question returned, and the existing ``CandidateQuestion``
    unchanged. No correctness flag, answer key, score, or HR metadata is
    representable in it (FR-03, FR-13, DD-19).

    Transaction ownership follows the established convention: both services
    execute their statements and never commit, roll back, or begin, and this
    route commits once after the navigation and the read have both succeeded. The
    commit is required, because the advanced position *is* the navigation: a
    response that named a new question while the database still held the old
    position would be a lie, and the next request would serve the previous
    question again. Every failure path rolls back explicitly, so a refused or
    failed request cannot leave the position advanced without the question that
    belongs to it.

    The raw token is never logged. The one log line below carries the attempt id
    and the position, both server-resolved, and no part of the credential
    (NFR-08).
    """

    try:
        validation = validate_invitation_token(db, request.token, for_update=True)
        if validation.attempt is None:
            raise _next_question_not_available()
        require_active_session(db, validation.attempt.id, request.session_id, request.session_generation)
        navigation = navigate_to_next_question(db, request.token)

        # The question is read at the position the navigation just persisted, not
        # at the position the request arrived on. Reading first and advancing
        # after would return the question the candidate has already seen.
        question = get_candidate_current_question(
            db, navigation.attempt_id, navigation.position
        )

        # Both services only executed statements; the route owns the commit. It
        # runs after the read so a retrieval failure cannot leave the position
        # advanced with no question returned for it.
        db.commit()
    except SessionClaimedError:
        db.rollback()
        raise _next_question_not_available() from None
    except CandidateNavigationError:
        # Every refusal from Issue #130 (an invitation that does not resolve to
        # an In Progress attempt, an active interruption, a missing or unusable
        # current position, an order that does not cover it, an attempt already on
        # its final question, and a concurrent advance) is mapped to the same
        # generic 409. The specific reason stays in the service's own log line and
        # never reaches the candidate.
        db.rollback()
        raise _next_question_not_available() from None
    except CandidateQuestionRetrievalError:
        # The navigation succeeded but the read did not, which means the attempt's
        # order and its position disagree. The rollback is what keeps that from
        # becoming a silently advanced attempt: the position returns to where it
        # was, and the candidate can retry.
        db.rollback()
        raise _next_question_not_available() from None
    except SQLAlchemyError:
        # A failed commit lands here too, so the rollback discards a partially
        # applied advance.
        db.rollback()
        raise _next_question_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise

    logger.info(
        "candidate_navigated_via_api attempt_id=%s position=%s is_final=%s",
        navigation.attempt_id,
        navigation.position,
        navigation.is_final,
    )

    return CandidateNextQuestionResponse(
        position=navigation.position,
        is_final=navigation.is_final,
        question=question,
    )


@router.post(
    "/submission",
    response_model=CandidateAssessmentSubmissionResponse,
    status_code=status.HTTP_200_OK,
)
def submit_assessment(
    request: CandidateSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateAssessmentSubmissionResponse:
    """Submit the candidate's attempt, or confirm it was already submitted.

    ``POST`` because the action writes. It is idempotent in effect: the attempt
    has one terminal state and one completion instant, so a retried request, a
    double-clicked button, and two concurrent requests all converge on the instant
    the first one recorded rather than moving it. That is what makes a retry after
    a dropped connection safe (NFR-04).

    The invitation bearer token is the only credential, so no HR authentication is
    required and none is accepted. The body is exactly ``{"token": ...}``:
    ``InvitationValidationRequest`` is a ``StrictModel`` with ``extra="forbid"``,
    so a candidate-supplied ``attempt_id``, ``candidate_id``, ``exam_id``,
    ``status``, ``submitted_at``, ``completed_at``, ``official_score``,
    ``max_score``, or ``unanswered_question_count`` is rejected with 422 before
    this handler runs. That is the mechanical reason a client cannot choose which
    attempt is submitted or when: there is no field to put either in.

    The two failure classes are different, and the docstring for each helper above
    is the authority on the boundary:

    * A **blank or whitespace-only token** (``""``, ``"   "``) is malformed input.
      The envelope's own non-blank validator refuses it, FastAPI answers 422, and
      this handler is never entered. A missing ``token`` field is the same 422.
    * An **unusable nonblank token** is well-formed input that names nothing
      usable: an unknown digest, an over-long value, or a value carrying
      whitespace or control characters. That reaches the service, which refuses
      it, and this route answers the generic 409.

    So 422 means "the request was not a valid request" and 409 means "the request
    was valid and the answer is no". Collapsing the two in prose would misdescribe
    which layer refuses what.

    The envelope is the one every token-bearing route in this module already uses,
    and the Issue #132 payload type is not involved at all. That type declares no
    fields and is left exactly as merged: the act of submitting is the request, so
    there is nothing for it to carry, and adding a token field to it would have
    been a second way to present the same credential. Reusing
    ``InvitationValidationRequest`` keeps one credential contract across
    ``/invitations/validate``, ``/identity-verification``, ``/consent``,
    ``/current-question``, ``/answer``, and ``/next-question``.

    This route owns no business rule. Issue #136's orchestration calls Issue
    #133's ``submit_candidate_assessment`` for the authoritative submission and
    then Issue #135's score calculation in its own transaction:

    * it validates the token under lock (Issue #85) and resolves the attempt
      strictly through the invitation, so no caller-named attempt is reachable;
    * it re-reads the attempt under ``SELECT ... FOR UPDATE`` with
      ``populate_existing``, so the status it decides on is the locked row rather
      than a stale identity-map copy, and the lock order stays invitation ->
      attempt;
    * it accepts only ``In Progress`` (transition) and ``Submitted`` (idempotent
      repeat), refusing ``Not Started``, ``Timed Out``, ``Interrupted``, and
      ``Cancelled`` without reporting them as a successful submission;
    * it refuses an ``In Progress`` attempt whose own deadline has passed and does
      not write ``Timed Out``, because the timeout transition belongs to its own
      issue;
    * it stamps ``assessment_attempts.completed_at`` from the server clock (FR-17)
      and never from the request, and preserves the original instant on a repeat;
    * it counts the unanswered questions over the attempt's full persisted
      ``AttemptQuestionOrder`` snapshot, so a question never presented counts
      exactly like one the candidate skipped, and a cleared answer
      (``selected_option_id IS NULL``) counts as unanswered;
    * it writes no ``CandidateAnswer`` row or order row, so previously saved
      answers and the question snapshot survive untouched (FR-19, NFR-04).

    Reaching the final question never submits the attempt (FR-07, FR-22). This
    route is only ever reached by an explicit candidate request; the
    next-question flow refuses to advance past the last position and leaves the
    status alone, and nothing in this module calls the submission service
    implicitly.

    The response is Issue #132's contract unchanged: ``status`` pinned to
    ``Submitted``, the timezone-aware server instant, and the unanswered count. No
    identifier of the attempt, candidate, exam, or invitation, no answer key, no
    correctness flag, no ``official_score`` or ``max_score``, and no per-question
    detail is representable in it (FR-03, FR-13, DD-19).

    Transaction ownership belongs to the orchestration: it commits the submission
    before scoring, then commits the score separately. A scoring failure leaves
    the attempt durably ``Submitted`` and permits a safe retry. The response still
    contains only the submission facts, never either score column.

    Four failure classes are mapped, and the mapping is the whole of this route's
    error policy:

    * ``SubmissionNotAllowedError`` and ``AttemptExpiredError`` are ordinary
      refusals: the attempt may not be submitted, or it ran out of time. Both are
      the generic 409, indistinguishable from each other.
    * ``InconsistentSubmissionStateError`` is not a refusal. The stored rows
      contradict each other, so there is no correct answer to give the candidate
      and nothing they could do about it. It is the generic 500, which is also what
      a persistence failure returns, so the two cannot be told apart from outside.
    * ``AttemptResolutionError`` and ``ScoreCalculationFailedError`` mean the
      submission is durable but the official score was not committed. They receive
      the same generic 500, and a repeated request can safely retry scoring.
    * Any other exception is not translated at all: it propagates unchanged after
      the rollback, and the server's own error handling decides what the client
      sees.

    Every one of those paths rolls back before it returns or re-raises.

    The raw token is never logged, and neither is the response body. The one log
    line below carries the status and the unanswered count, both server-resolved,
    and no part of the credential (NFR-08).
    """

    try:
        validation = validate_invitation_token(db, request.token, for_update=True)
        if validation.attempt is None:
            raise _submission_not_allowed()
        require_active_session(db, validation.attempt.id, request.session_id, request.session_generation)
        result = submit_and_score_assessment(db, request.token)
        # The orchestration commits submission and scoring in separate units.
        # Keep the candidate response contract unchanged: it excludes score data.
        response = CandidateAssessmentSubmissionResponse(
            status=result.status,
            submitted_at=result.submitted_at,
            unanswered_question_count=result.unanswered_question_count,
        )
    except SessionClaimedError:
        db.rollback()
        raise _submission_not_allowed() from None
    except (SubmissionNotAllowedError, AttemptExpiredError):
        # Ordinary refusals from Issue #133: an unusable nonblank token, an
        # invitation with no attempt, a Not Started attempt, a terminal status
        # other than Submitted, and an expired In Progress attempt. All are the
        # same generic 409. A blank token never arrives here; request validation
        # answered 422 before the handler ran. The specific reason stays in the
        # service's own log line and never reaches the candidate.
        db.rollback()
        raise _submission_not_allowed() from None
    except InconsistentSubmissionStateError:
        # The rows contradict each other: the attempt does not belong to the
        # resolved invitation, or it is Submitted with no completion instant.
        # That is a corrupt state, not a refusal, so it must not be reported as a
        # 409 the candidate could act on. It shares the generic 500 with a
        # persistence failure, and its detail is never exposed.
        db.rollback()
        raise _submission_failed() from None
    except (AttemptResolutionError, ScoreCalculationFailedError):
        # Submission is durable if scoring fails; return a generic server error
        # so the candidate can safely retry the idempotent orchestration.
        db.rollback()
        raise _submission_failed() from None
    except SQLAlchemyError:
        # A failed commit lands here too, so the rollback discards a partially
        # applied transition.
        db.rollback()
        raise _submission_failed() from None
    except Exception:
        # An unrecognized defect is not translated into an HTTP response: the
        # exception propagates unchanged and the server's own error handling
        # decides what the client sees. The rollback still runs first.
        db.rollback()
        raise

    logger.info(
        "candidate_assessment_submitted_via_api status=%s unanswered=%s",
        response.status,
        response.unanswered_question_count,
    )

    return response
