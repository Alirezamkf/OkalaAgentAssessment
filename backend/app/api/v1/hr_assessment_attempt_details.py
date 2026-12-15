"""Authenticated, read-only HR endpoint for one assessment attempt (Issue #171)."""

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.hr_assessment_attempt_details import (
    AttemptDetailsAdministratorResponse,
    AttemptDetailsEventCountsResponse,
    AttemptDetailsEventResponse,
    AttemptDetailsRecordingResponse,
    HRAssessmentAttemptDetailsResponse,
)
from app.services.exam_attempt_details import (
    ExamAttemptDetailsNotFoundError,
    get_assessment_attempt_details,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-assessment-attempt-details"])


@router.get(
    "/exams/{exam_id}/attempts/{attempt_id}",
    response_model=HRAssessmentAttemptDetailsResponse,
    status_code=status.HTTP_200_OK,
)
def get_hr_assessment_attempt_details(
    exam_id: int = Path(ge=1),
    attempt_id: int = Path(ge=1),
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> HRAssessmentAttemptDetailsResponse:
    """Return persisted, exam-scoped attempt details to an authenticated HR user."""

    try:
        item = get_assessment_attempt_details(
            db, exam_id=exam_id, attempt_id=attempt_id
        )
    except ExamAttemptDetailsNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attempt not found",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Attempt details could not be retrieved",
        ) from None

    counts = item.event_counts
    return HRAssessmentAttemptDetailsResponse(
        attempt_id=item.attempt_id,
        exam_id=item.exam_id,
        candidate_id=item.candidate_id,
        first_name=item.first_name,
        last_name=item.last_name,
        email=item.email,
        phone=item.phone,
        status=item.status,
        created_at=item.created_at,
        started_at=item.started_at,
        completed_at=item.completed_at,
        net_duration_seconds=item.net_duration_seconds,
        official_score=item.official_score,
        max_score=item.max_score,
        recording_completeness=item.recording_completeness,
        recordings=[
            AttemptDetailsRecordingResponse(
                recording_id=recording.recording_id,
                source=recording.source,
                status=recording.status,
                started_at=recording.started_at,
                ended_at=recording.ended_at,
                file_size_bytes=recording.file_size_bytes,
                media_type=recording.media_type,
            )
            for recording in item.recordings
        ],
        event_counts=AttemptDetailsEventCountsResponse(
            total_event_count=counts.total_event_count,
            tab_hidden_count=counts.tab_hidden_count,
            tab_visible_count=counts.tab_visible_count,
            copy_attempt_count=counts.copy_attempt_count,
            paste_attempt_count=counts.paste_attempt_count,
            idle_count=counts.idle_count,
        ),
        events=[
            AttemptDetailsEventResponse(
                event_id=event.event_id,
                event_type=event.event_type,
                occurred_at=event.occurred_at,
                duration_seconds=event.duration_seconds,
            )
            for event in item.events
        ],
        hr_decision=item.hr_decision,
        hr_decided_by=(
            AttemptDetailsAdministratorResponse(
                user_id=item.hr_decided_by.user_id,
                first_name=item.hr_decided_by.first_name,
                last_name=item.hr_decided_by.last_name,
            )
            if item.hr_decided_by is not None
            else None
        ),
        hr_decision_updated_at=item.hr_decision_updated_at,
    )
