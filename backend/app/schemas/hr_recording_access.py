"""Safe response schemas for HR recording availability (Issue #177)."""

from app.models.recording_metadata import RecordingStatus
from app.schemas.base import StrictModel
from app.services.hr_recording_access import (
    RecordingAccessMode,
    RecordingAvailability,
)


class HRRecordingSourceAccessResponse(StrictModel):
    """Availability metadata for one independent recording source."""

    recording_id: int | None
    source: str
    status: RecordingStatus | None
    availability: RecordingAvailability
    access_mode: RecordingAccessMode | None


class HRAttemptRecordingAccessResponse(StrictModel):
    """Recording availability metadata scoped to one exam attempt."""

    exam_id: int
    attempt_id: int
    recordings: list[HRRecordingSourceAccessResponse]
