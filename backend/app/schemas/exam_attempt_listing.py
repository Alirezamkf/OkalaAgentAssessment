"""Response contract for the authenticated HR exam attempt listing."""

from datetime import datetime
from decimal import Decimal

from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.schemas.base import StrictModel
from app.services.exam_attempt_listing import RecordingCompleteness


class DecisionAdministratorResponse(StrictModel):
    """Minimal identity of the administrator responsible for the latest decision."""

    user_id: int
    first_name: str
    last_name: str


class ExamAttemptListingResponse(StrictModel):
    """Safe HR attempt listing fields, including recording and decision data."""

    model_config = StrictModel.model_config | {"from_attributes": True}

    attempt_id: int
    candidate_id: int
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: AttemptStatus
    started_at: datetime | None
    completed_at: datetime | None
    net_duration_seconds: int | None
    official_score: Decimal | None
    max_score: Decimal | None
    recording_completeness: RecordingCompleteness
    total_event_count: int
    tab_hidden_count: int
    tab_visible_count: int
    copy_attempt_count: int
    paste_attempt_count: int
    idle_count: int
    hr_decision: HRDecision
    hr_decided_by: DecisionAdministratorResponse | None
    hr_decision_updated_at: datetime | None
