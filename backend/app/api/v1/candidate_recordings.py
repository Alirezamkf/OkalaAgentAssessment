"""Candidate-facing recording session lifecycle endpoint (Issue #117).

The route resolves the invitation bearer token and delegates recording metadata
writes and status transitions to Issue #116. It never activates or changes an
assessment attempt; Issue #120 remains the sole owner of assessment startup.
"""

from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.models.candidate_consent import CandidateConsent
from app.schemas.candidate_recording_session import (
    CandidateRecordingSessionInputError,
    CandidateRecordingSessionRequest,
    CandidateRecordingSessionResponse,
    validate_candidate_recording_session_request,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import RecordingInitializationRequest, RecordingSourceResult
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


@router.post(
    "/recording-session",
    response_model=CandidateRecordingSessionResponse,
    status_code=status.HTTP_200_OK,
)
def update_candidate_recording_session(
    request: CandidateRecordingSessionRequest,
    db: Session = Depends(get_db),
) -> CandidateRecordingSessionResponse:
    """Initialize one source or advance its persisted lifecycle.

    The invitation token is the only credential. The server resolves its prepared
    attempt; the client cannot supply an attempt id. Before a Not Started attempt
    can acquire recording metadata, identity and the one positive consent must
    already be persisted (PRD section 5.2 and FR-15/FR-16).

    An In Progress attempt may report source-specific lifecycle changes while its
    invitation remains resumable. Terminal attempts are refused. The service
    flushes but does not commit; this route owns the transaction.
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

        if request.status is None:
            initialize_source(
                db,
                RecordingInitializationRequest(
                    attempt_id=attempt.id,
                    session_id=request.session_id,
                    source=request.source,
                ),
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
    except (
        AttemptNotEligibleError,
        SourceNotInitializedError,
        InvalidRecordingTransitionError,
    ):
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
