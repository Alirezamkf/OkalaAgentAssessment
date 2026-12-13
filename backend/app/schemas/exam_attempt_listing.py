"""Response contract for the authenticated HR exam attempt listing."""

from datetime import datetime
from decimal import Decimal

from app.models.assessment_attempt import AttemptStatus
from app.schemas.base import StrictModel


class ExamAttemptListingResponse(StrictModel):
    """The exact safe fields exposed by the Issue #158 listing service."""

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
