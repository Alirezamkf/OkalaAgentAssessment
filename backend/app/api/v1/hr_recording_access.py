"""Authenticated HR recording availability endpoint (Issue #177)."""

from fastapi import APIRouter, Depends, HTTPException, Path, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.dependencies.recording_access_storage import (
    get_recording_resource_storage,
)
from app.database.connection import get_db
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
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


@router.get("/exams/{exam_id}/attempts/{attempt_id}/recordings/{source}/media")
def stream_hr_attempt_recording(
    request: Request,
    exam_id: int = Path(ge=1),
    attempt_id: int = Path(ge=1),
    source: str = Path(pattern="^(webcam|screen)$"),
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
    storage: RecordingResourceStorage = Depends(get_recording_resource_storage),
):
    """Stream only a finalized source after the availability service authorizes it."""
    try:
        access = get_attempt_recording_access(
            db, attempt_id=attempt_id, exam_id=exam_id, actor=actor, storage=storage
        )
    except RecordingAccessForbiddenError:
        raise HTTPException(status_code=403, detail="HR recording access is forbidden") from None
    except RecordingAccessAttemptNotFoundError:
        raise HTTPException(status_code=404, detail="Recording not found") from None
    item = next((entry for entry in access.sources if entry.source == source), None)
    recording = db.scalar(select(RecordingMetadata).where(
        RecordingMetadata.attempt_id == attempt_id,
        RecordingMetadata.source == source,
        RecordingMetadata.status == RecordingStatus.COMPLETED,
    ))
    if item is None or item.availability.value != "available" or recording is None or not recording.storage_reference:
        raise HTTPException(status_code=404, detail="Finalized recording is unavailable")

    size = storage.finalized_size(recording.storage_reference)
    if size is None or size <= 0:
        raise HTTPException(status_code=404, detail="Finalized recording is unavailable")
    range_header = request.headers.get("range")
    start, end, partial = 0, size - 1, False
    if range_header:
        if not range_header.startswith("bytes=") or "," in range_header:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        try:
            first, last = range_header[6:].split("-", 1)
            if first:
                start = int(first)
                end = min(int(last), size - 1) if last else size - 1
            else:
                suffix = int(last)
                if suffix <= 0:
                    raise ValueError
                start, end = max(0, size - suffix), size - 1
            if start < 0 or start >= size or end < start:
                raise ValueError
        except ValueError:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        partial = True

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if partial:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(
        storage.stream_finalized_resource(recording.storage_reference, start, end - start + 1),
        status_code=206 if partial else 200,
        media_type="video/webm",
        headers=headers,
    )


@router.get(
    "/exams/{exam_id}/attempts/{attempt_id}/recordings",
    response_model=HRAttemptRecordingAccessResponse,
    status_code=status.HTTP_200_OK,
)
def get_hr_attempt_recording_access(
    response: Response,
    exam_id: int = Path(ge=1),
    attempt_id: int = Path(ge=1),
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
    storage: RecordingResourceStorage = Depends(get_recording_resource_storage),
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
