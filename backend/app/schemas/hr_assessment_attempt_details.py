"""Safe response contracts for the HR assessment attempt details API (Issue #171)."""

from datetime import datetime
from decimal import Decimal

from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.models.attempt_event import AttemptEventType
from app.models.recording_metadata import RecordingStatus
from app.schemas.base import StrictModel


class AttemptDetailsAdministratorResponse(StrictModel):
    user_id: int
    first_name: str
    last_name: str


class AttemptDetailsRecordingResponse(StrictModel):
    recording_id: int
    source: str
    status: RecordingStatus
    started_at: datetime | None
    ended_at: datetime | None
    file_size_bytes: int | None
    media_type: str | None


class AttemptDetailsEventResponse(StrictModel):
    event_id: int
    event_type: AttemptEventType
    occurred_at: datetime
    duration_seconds: int | None


class AttemptDetailsEventCountsResponse(StrictModel):
    total_event_count: int
    tab_hidden_count: int
    tab_visible_count: int
    copy_attempt_count: int
    paste_attempt_count: int
    idle_count: int


class HRAssessmentAttemptDetailsResponse(StrictModel):
    """Only fields explicitly approved for HR attempt inspection."""

    attempt_id: int
    exam_id: int
    candidate_id: int
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: AttemptStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    net_duration_seconds: int | None
    official_score: Decimal | None
    max_score: Decimal | None
    recording_completeness: str
    recordings: list[AttemptDetailsRecordingResponse]
    event_counts: AttemptDetailsEventCountsResponse
    events: list[AttemptDetailsEventResponse]
    hr_decision: HRDecision
    hr_decided_by: AttemptDetailsAdministratorResponse | None
    hr_decision_updated_at: datetime | None
