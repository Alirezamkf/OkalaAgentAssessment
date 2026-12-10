"""Candidate-facing recording session endpoint (Issue #117 / Issue #142).

The route resolves the invitation bearer token, delegates source lifecycle
updates to Issue #116, and delegates interruption/recovery decisions to the
authoritative recording interruption service. It never activates an attempt;
Issue #120 remains the sole owner of assessment startup.
"""

from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.core.config import load_session_capability_derivation_secret
from app.models.assessment_attempt import AttemptStatus
from app.models.candidate_consent import CandidateConsent
from app.models.recording_metadata import RecordingStatus
from app.schemas.candidate_recording_session import (
    CandidateRecordingRecoveryState,
    CandidateRecordingSessionInputError,
    CandidateRecordingSessionRequest,
    CandidateRecordingSessionResponse,
    validate_candidate_recording_session_request,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import (
    RecordingInitializationRequest,
    RecordingSource,
    RecordingSourceResult,
)
from app.services.recording_interruption import (
    InterruptionOutcome,
    InterruptionSource,
    RecordingInterruptionError,
    get_interruption_state,
    report_source_recovered,
    report_source_unavailable,
)
from app.services.candidate_reentry import (
    AttemptNotEligibleForSessionError,
    SessionBootstrapNonceError,
    SessionBootstrapUnavailableError,
    SessionClaimedError,
    establish_session,
)
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_session import (
    AttemptNotEligibleError,
    InvalidRecordingMetadataError,
    InvalidRecordingTransitionError,
    SourceNotInitializedError,
    get_session,
    initialize_source,
    transition_source,
)

router = APIRouter(prefix="/api/v1/candidates", tags=["candidates"])


def _unavailable() -> HTTPException:
    """One generic refusal for unknown, ineligible, or terminal invitations."""

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Recording session is not available for this invitation",
    )


def _invalid_transition() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Recording session status transition is not allowed",
    )


def _source_result(recording) -> RecordingSourceResult:
    """Project only approved public metadata; never expose storage_reference."""

    def aware_utc(value):
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    return RecordingSourceResult(
        source=recording.source,
        status=recording.status,
        started_at=aware_utc(recording.started_at),
        ended_at=aware_utc(recording.ended_at),
        media_type=recording.media_type,
        file_size_bytes=recording.file_size_bytes,
    )


def _recovery_result(db: Session, attempt_id: int) -> CandidateRecordingRecoveryState:
    """Project only the interruption service's persisted server-side state."""

    state = get_interruption_state(db, attempt_id)
    return CandidateRecordingRecoveryState(
        paused=state.recording_paused,
        open_sources=tuple(
            RecordingSource(source.value) for source in state.open_sources
        ),
        deadline_at=state.recovery_deadline_at,
        remaining_seconds=state.remaining_seconds,
    )


@router.post(
    "/recording-session",
    response_model=CandidateRecordingSessionResponse,
    status_code=status.HTTP_200_OK,
)
def update_candidate_recording_session(
    request: CandidateRecordingSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateRecordingSessionResponse:
    """Initialize a source or report its interruption/recovery state.

    The invitation token is the only credential. The server resolves its prepared
    attempt; the client cannot supply an attempt id. Before a Not Started attempt
    can acquire recording metadata, identity and the one positive consent must
    already be persisted (PRD section 5.2 and FR-15/FR-16).

    An In Progress attempt may report source-specific lifecycle changes while its
    invitation remains resumable. Webcam and screen interruption/recovery is
    decided by the server-side service and returned from persisted state; a
    logical session id is only correlation data. Terminal attempts are refused.
    The services flush but do not commit; this route owns the transaction.
    """

    try:
        token = validate_candidate_recording_session_request(request)
        invitation_result = validate_invitation_token(db, token, for_update=True)

        invitation = invitation_result.invitation
        attempt = invitation_result.attempt
        expected_outcome = (
            InvitationValidationOutcome.ELIGIBLE
            if attempt is not None and attempt.status is AttemptStatus.NOT_STARTED
            else InvitationValidationOutcome.IN_PROGRESS
        )
        if (
            invitation is None
            or attempt is None
            or attempt.status not in {AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS}
            or invitation_result.outcome is not expected_outcome
            or invitation.identity_verified_at is None
        ):
            db.rollback()
            raise _unavailable()

        consent = db.scalar(
            select(CandidateConsent).where(
                CandidateConsent.exam_invitation_id == invitation.id
            )
        )
        if consent is None:
            db.rollback()
            raise _unavailable()

        # Issue #144: every recording-session call passes through the session
        # ownership guard first. The first call on an unowned attempt claims it
        # and receives the capability; every later call must present that
        # capability, and a different browser is refused and recorded. This runs
        # before any source reaches Recording, so the attempt is never left
        # unowned for a second browser to take over.
        #
        # The derivation key is loaded here rather than at import time so a
        # deployment that has not configured it still serves every other route,
        # and so a claim that cannot be recovered fails as an operational fault
        # instead of a candidate refusal. It is read from the environment per
        # call: one dictionary lookup, and it keeps the secret out of module
        # state. A missing or too-short value is not fatal here; the ownership
        # service refuses the claim before writing, which leaves the attempt
        # unowned and claimable rather than owned and unrecoverable.
        derivation_secret = load_session_capability_derivation_secret()
        derivation_key = (
            derivation_secret.get_secret_value() if derivation_secret is not None else None
        )
        claim = establish_session(
            db,
            attempt.id,
            request.session_capability,
            bootstrap_nonce=request.bootstrap_nonce,
            derivation_key=derivation_key,
        )

        if request.status is None:
            initialize_source(
                db,
                RecordingInitializationRequest(
                    attempt_id=attempt.id,
                    session_id=request.session_id,
                    source=request.source,
                ),
            )
        elif request.status is RecordingStatus.INTERRUPTED:
            if request.media_type is not None or request.file_size_bytes is not None:
                raise CandidateRecordingSessionInputError(
                    "Invalid recording session request"
                )
            report_source_unavailable(
                db,
                attempt.id,
                InterruptionSource(request.source.value),
            )
        elif request.status is RecordingStatus.RECORDING:
            prior_session = get_session(db, attempt.id, request.session_id)
            source_row = next(
                (
                    row
                    for row in prior_session.sources
                    if row.source == request.source.value
                ),
                None,
            )
            interruption_state = get_interruption_state(db, attempt.id)
            source_open = InterruptionSource(request.source.value) in (
                interruption_state.open_sources
            )
            if (
                source_row is not None
                and source_row.status is RecordingStatus.INTERRUPTED
            ):
                if not source_open:
                    db.rollback()
                    raise _invalid_transition()
                if request.media_type is not None or request.file_size_bytes is not None:
                    raise CandidateRecordingSessionInputError(
                        "Invalid recording session request"
                    )
                recovery = report_source_recovered(
                    db,
                    attempt.id,
                    InterruptionSource(request.source.value),
                )
                if recovery.outcome is InterruptionOutcome.BUDGET_EXHAUSTED:
                    # The service owns this terminal transition. Persist it while
                    # refusing the late recovery update to the candidate.
                    db.commit()
                    raise _invalid_transition()
            elif source_open:
                db.rollback()
                raise _invalid_transition()
            else:
                transition_source(
                    db,
                    attempt.id,
                    request.source,
                    request.status,
                    media_type=request.media_type,
                    file_size_bytes=request.file_size_bytes,
                )
        else:
            transition_source(
                db,
                attempt.id,
                request.source,
                request.status,
                media_type=request.media_type,
                file_size_bytes=request.file_size_bytes,
            )

        state = get_session(db, attempt.id, request.session_id)
        response = CandidateRecordingSessionResponse(
            session_id=request.session_id,
            sources=tuple(_source_result(row) for row in state.sources),
            recovery=_recovery_result(db, attempt.id),
            # Populated only when this call minted the capability, so the
            # credential is handed over once and not repeated on every update.
            session_capability=claim.capability,
        )
        db.commit()
        return response

    except CandidateRecordingSessionInputError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recording session request",
        ) from None
    except ValidationError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid recording session request",
        ) from None
    except HTTPException:
        raise
    except SessionClaimedError:
        # Issue #144: another browser owns this attempt. The refusal is the same
        # uniform one used for every other ineligible case, so the response does
        # not reveal that a session exists and is held elsewhere. The
        # ConcurrentSessionBlocked event the service appended is committed first,
        # because the audit trail of a blocked takeover must survive the refusal;
        # this follows the same pattern the budget-exhausted recovery path above
        # already uses.
        db.commit()
        raise _unavailable() from None
    except SessionBootstrapNonceError:
        # The request itself is incomplete: a new ownership claim needs a
        # 64-character lowercase hexadecimal bootstrap nonce, and the browser did
        # not send a usable one. This is the client's error, so it is a 422 rather
        # than a 500, and the Frontend can fix it by generating a nonce and
        # resending. Nothing was written, so the attempt is still unowned.
        #
        # The detail is fixed and carries no input, so neither the nonce nor the
        # capability can be echoed back through the error body.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A bootstrap nonce is required to establish a recording session",
        ) from None
    except SessionBootstrapUnavailableError:
        # The deployment has no usable session capability derivation secret, so no
        # recoverable ownership can be created. This is an operational fault, not a
        # candidate refusal: nothing was written, the attempt is still unowned and
        # still claimable once the deployment is fixed, and the candidate is told
        # the server failed rather than that their session is gone.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Recording session could not be updated",
        ) from None
    except (
        AttemptNotEligibleForSessionError,
        AttemptNotEligibleError,
        SourceNotInitializedError,
        InvalidRecordingTransitionError,
    ):
        db.rollback()
        raise _invalid_transition() from None
    except RecordingInterruptionError:
        db.rollback()
        raise _invalid_transition() from None
    except InvalidRecordingMetadataError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid recording metadata",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Recording session could not be updated",
        ) from None
    except Exception:
        db.rollback()
        raise
