"""Candidate assessment start endpoint (Issue #111)."""

import logging
from datetime import timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.schemas.assessment_startup_orchestration import StartupOutcome
from app.services import assessment_startup_orchestration as startup_orchestration
from app.schemas.candidate_assessment_start import (
    CandidateAssessmentStartInputError,
    CandidateAssessmentStartOutcome,
    CandidateAssessmentStartRequest,
    CandidateAssessmentStartResponse,
    CandidateAssessmentPrepareResponse,
)
from app.services.assessment_startup_orchestration import (
    StartupOrchestrationError,
    start_assessment,
)
from app.services.candidate_assessment_attempt_preparation import (
    AttemptPreparationStatus,
    prepare_candidate_assessment_attempt,
)
from app.services.candidate_reentry import (
    require_active_session,
    establish_session,
    heartbeat_session,
    SessionClaimedError,
)
from app.services.invitation_validation import validate_invitation_token
from app.schemas.candidate_assessment_start import validate_assessment_start_request
from app.services.recording_interruption import get_interruption_state
from app.services.recording_session import get_session
from app.schemas.recording_session import RecordingSource
from app.models.recording_metadata import RecordingStatus

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/candidates", tags=["candidates"])

_PREPARED_STATUSES = {
    AttemptPreparationStatus.PREPARED,
    AttemptPreparationStatus.ALREADY_PREPARED,
    AttemptPreparationStatus.RESUMED,
}


@router.post("/assessment/heartbeat", status_code=status.HTTP_200_OK)
def heartbeat_candidate_assessment(
    request: CandidateAssessmentStartRequest,
    db: Session = Depends(get_db),
) -> dict[str, object]:
    """Refresh the current browser lease without changing the attempt deadline."""
    try:
        token = validate_assessment_start_request(request)
        resolved = validate_invitation_token(db, token, for_update=True)
        if resolved.attempt is None:
            db.rollback()
            raise _not_available()
        expires_at = heartbeat_session(
            db,
            resolved.attempt.id,
            request.session_id,
            request.session_generation,
            now_fn=startup_orchestration._utc_now,
        )
        attempt = resolved.attempt
        permitted = False
        if attempt.status is AttemptStatus.IN_PROGRESS:
            now = startup_orchestration._utc_now()
            interruption = get_interruption_state(db, attempt.id, now=now)
            recording = get_session(db, attempt.id, request.session_id)
            ready_sources = {
                row.source for row in recording.sources
                if row.status is RecordingStatus.RECORDING
            }
            permitted = (
                not interruption.recording_paused
                and not interruption.over_budget
                and set(RecordingSource) <= ready_sources
                and attempt.deadline_at is not None
                and (
                    attempt.deadline_at.replace(tzinfo=timezone.utc)
                    if attempt.deadline_at.tzinfo is None
                    else attempt.deadline_at
                ) > now
            )
        db.commit()
        return {"lease_expires_at": expires_at, "interaction_permitted": permitted}
    except CandidateAssessmentStartInputError:
        db.rollback()
        raise HTTPException(status_code=400, detail="Invalid assessment heartbeat request") from None
    except HTTPException:
        db.rollback()
        raise
    except SessionClaimedError:
        db.rollback()
        raise _not_available() from None
    except SQLAlchemyError:
        db.rollback()
        raise _start_failed() from None


@router.post(
    "/assessment/prepare",
    response_model=CandidateAssessmentPrepareResponse,
    status_code=status.HTTP_200_OK,
)
def prepare_candidate_assessment(
    request: CandidateAssessmentStartRequest,
    db: Session = Depends(get_db),
) -> CandidateAssessmentPrepareResponse:
    """Prepare/reuse the invitation Attempt without activating the assessment."""
    try:
        prepared = prepare_candidate_assessment_attempt(db, request)
        if (
            prepared.status not in _PREPARED_STATUSES
            or prepared.attempt is None
            or prepared.attempt.status is not AttemptStatus.NOT_STARTED
        ):
            db.rollback()
            raise _not_available()

        attempt = prepared.attempt
        if attempt.active_session_id_hash is None:
            claim = establish_session(db, attempt.id, request.session_id)
            if request.session_generation != 1:
                db.rollback()
                raise _not_available()
        else:
            require_active_session(
                db, attempt.id, request.session_id, request.session_generation
            )
        response = CandidateAssessmentPrepareResponse(
            attempt_id=attempt.id,
            status=AttemptStatus.NOT_STARTED,
        )
        db.commit()
        return response
    except CandidateAssessmentStartInputError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid assessment preparation request",
        ) from None
    except HTTPException:
        db.rollback()
        raise
    except SessionClaimedError:
        db.rollback()
        raise _not_available() from None
    except (SQLAlchemyError,):
        db.rollback()
        raise _start_failed() from None


def _not_available() -> HTTPException:
    """Return one refusal for every invalid or ineligible invitation."""

    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Assessment cannot be started for this invitation",
    )


def _start_failed() -> HTTPException:
    """Return a fixed error without database, token, or candidate details."""

    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Assessment start could not be completed",
    )


@router.post(
    "/assessment/start",
    response_model=CandidateAssessmentStartResponse,
    status_code=status.HTTP_200_OK,
)
def start_candidate_assessment(
    request: CandidateAssessmentStartRequest,
    db: Session = Depends(get_db),
) -> CandidateAssessmentStartResponse:
    """Prepare/reuse the token's attempt, then delegate activation to Issue #120.

    The preparation service locks the invitation and owns only its preparation
    unit. The startup service follows the established exam -> invitation ->
    attempt lock order. Committing the prepared attempt between those calls
    releases the invitation lock before startup acquires the exam lock, avoiding
    a lock-order inversion while preserving the approved prepared-attempt
    lifecycle if camera or screen readiness is not yet satisfied.

    Both services leave transaction ownership to this route. Only their two
    successful startup outcomes cross the API boundary; all refusals use the
    same fixed response. Neither the request model nor this route logs the raw
    invitation token.
    """

    try:
        token = validate_assessment_start_request(request)
        resolved = validate_invitation_token(db, token, for_update=True)
        if resolved.attempt is None:
            db.rollback()
            raise _not_available()
        require_active_session(
            db, resolved.attempt.id, request.session_id, request.session_generation
        )
        prepared = prepare_candidate_assessment_attempt(db, request)
        if prepared.status not in _PREPARED_STATUSES or prepared.attempt is None:
            db.rollback()
            raise _not_available()

        attempt_id = prepared.attempt.id
        # Preparation locks invitation before startup's exam-first lock order.
        # Persist/release that unit before asking the startup service to activate.
        db.commit()

        startup = start_assessment(db, attempt_id)
        if startup.outcome is StartupOutcome.STARTED:
            public_outcome = CandidateAssessmentStartOutcome.STARTED
        elif startup.outcome is StartupOutcome.RESUMED:
            public_outcome = CandidateAssessmentStartOutcome.RESUMED
        else:
            db.rollback()
            raise _not_available()

        response = CandidateAssessmentStartResponse(
            outcome=public_outcome,
            attempt_id=startup.attempt_id,
            status=startup.status,
            started_at=startup.started_at,
            deadline_at=startup.deadline_at,
            remaining_seconds=max(
                0,
                int((startup.deadline_at - startup_orchestration._utc_now()).total_seconds()),
            ),
        )
        db.commit()
        logger.info(
            "candidate_assessment_start_succeeded attempt_id=%s outcome=%s",
            startup.attempt_id,
            public_outcome.value,
        )
        return response
    except CandidateAssessmentStartInputError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid assessment start request",
        ) from None
    except HTTPException:
        db.rollback()
        raise
    except SessionClaimedError:
        db.rollback()
        raise _not_available() from None
    except (StartupOrchestrationError, SQLAlchemyError):
        db.rollback()
        raise _start_failed() from None
    except Exception:
        db.rollback()
        raise
