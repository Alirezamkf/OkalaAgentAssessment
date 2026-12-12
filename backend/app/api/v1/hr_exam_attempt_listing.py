"""Authenticated HR endpoint for listing attempts belonging to one exam."""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.schemas.exam_attempt_listing import ExamAttemptListingResponse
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
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> list[ExamAttemptListingResponse]:
    """Return the safe attempt listing for one exam to authenticated HR."""

    try:
        return list_exam_attempts(
            db,
            exam_id=exam_id,
            status=attempt_status,
        )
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
