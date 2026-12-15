"""Response contract for the authenticated HR exam attempt listing."""

from datetime import datetime
from decimal import Decimal
from enum import Enum

from pydantic import Field

from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.schemas.base import StrictModel


class RecordingCompleteness(str, Enum):
    """Derived recording completeness values exposed by this API contract."""

    COMPLETE = "Complete"
    INCOMPLETE = "Incomplete"
    NONE = "None"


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
    total_event_count: int = Field(ge=0)
    tab_hidden_count: int = Field(ge=0)
    tab_visible_count: int = Field(ge=0)
    copy_attempt_count: int = Field(ge=0)
    paste_attempt_count: int = Field(ge=0)
    idle_count: int = Field(ge=0)
    hr_decision: HRDecision
    hr_decided_by: DecisionAdministratorResponse | None
    hr_decision_updated_at: datetime | None
