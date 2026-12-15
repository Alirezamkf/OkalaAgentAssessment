"""Authenticated HR endpoint for listing attempts belonging to one exam."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.schemas.exam_attempt_listing import (
    DecisionAdministratorResponse,
    ExamAttemptListingResponse,
    RecordingCompleteness,
)
from app.services.exam_attempt_listing import (
    ExamAttemptListingNotFoundError,
    list_exam_attempts,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1", tags=["HR exam attempts"])


@router.get(
    "/exams/{exam_id}/attempts",
    response_model=list[ExamAttemptListingResponse],
    status_code=status.HTTP_200_OK,
)
def list_exam_attempts_route(
    exam_id: int,
    attempt_status: AttemptStatus | None = Query(default=None, alias="status"),
    recording_completeness: RecordingCompleteness | None = Query(default=None),
    hr_decision: HRDecision | None = Query(default=None),
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> list[ExamAttemptListingResponse]:
    """Return the safe attempt listing and supported filters to authenticated HR."""

    try:
        items = list_exam_attempts(
            db,
            exam_id=exam_id,
            status=attempt_status,
            recording_completeness=recording_completeness,
            hr_decision=hr_decision,
        )
        return [
            ExamAttemptListingResponse(
                attempt_id=item.attempt_id,
                candidate_id=item.candidate_id,
                first_name=item.first_name,
                last_name=item.last_name,
                email=item.email,
                phone=item.phone,
                status=item.status,
                started_at=item.started_at,
                completed_at=item.completed_at,
                net_duration_seconds=item.net_duration_seconds,
                official_score=item.official_score,
                max_score=item.max_score,
                recording_completeness=item.recording_completeness,
                total_event_count=item.event_counts.total_event_count,
                tab_hidden_count=item.event_counts.tab_hidden_count,
                tab_visible_count=item.event_counts.tab_visible_count,
                copy_attempt_count=item.event_counts.copy_attempt_count,
                paste_attempt_count=item.event_counts.paste_attempt_count,
                idle_count=item.event_counts.idle_count,
                hr_decision=item.hr_decision,
                hr_decided_by=(
                    DecisionAdministratorResponse(
                        user_id=item.hr_decided_by.user_id,
                        first_name=item.hr_decided_by.first_name,
                        last_name=item.hr_decided_by.last_name,
                    )
                    if item.hr_decided_by is not None
                    else None
                ),
                hr_decision_updated_at=item.hr_decision_updated_at,
            )
            for item in items
        ]
    except ExamAttemptListingNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exam not found",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Exam attempts could not be listed",
        ) from None
