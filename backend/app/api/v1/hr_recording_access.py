"""Authenticated HR recording availability endpoint (Issue #177)."""

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.dependencies.recording_access_storage import (
    get_recording_resource_storage,
)
from app.database.connection import get_db
from app.schemas.hr_recording_access import (
    HRAttemptRecordingAccessResponse,
    HRRecordingSourceAccessResponse,
)
from app.services.hr_recording_access import (
    RecordingAccessAttemptNotFoundError,
    RecordingAccessForbiddenError,
    get_attempt_recording_access,
)
from app.services.user_session import AuthenticatedHR
from app.storage.recording_access_storage import RecordingResourceStorage

router = APIRouter(prefix="/api/v1/hr", tags=["hr-recording-access"])


@router.get(
    "/exams/{exam_id}/attempts/{attempt_id}/recordings",
    response_model=HRAttemptRecordingAccessResponse,
    status_code=status.HTTP_200_OK,
)
def get_hr_attempt_recording_access(
    exam_id: int = Path(ge=1),
    attempt_id: int = Path(ge=1),
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
    storage: RecordingResourceStorage = Depends(get_recording_resource_storage),
    response: Response = None,
) -> HRAttemptRecordingAccessResponse:
    """Return safe source-level availability without granting media delivery."""

    try:
        item = get_attempt_recording_access(
            db,
            attempt_id=attempt_id,
            exam_id=exam_id,
            actor=actor,
            storage=storage,
        )
    except RecordingAccessForbiddenError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="HR recording access is forbidden",
        ) from None
    except RecordingAccessAttemptNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attempt not found",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Recording availability could not be retrieved",
        ) from None

    if response is not None:
        response.headers["Cache-Control"] = "no-store"

    return HRAttemptRecordingAccessResponse(
        exam_id=exam_id,
        attempt_id=item.attempt_id,
        recordings=[
            HRRecordingSourceAccessResponse(
                recording_id=recording.recording_id,
                source=recording.source,
                status=recording.status,
                availability=recording.availability,
                access_mode=recording.access_mode,
            )
            for recording in item.sources
        ],
    )
