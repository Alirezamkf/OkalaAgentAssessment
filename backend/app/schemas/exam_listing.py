"""Response contract for the authenticated HR exam listing endpoint."""

from datetime import datetime

from app.models.exam import ExamStatus
from app.schemas.base import StrictModel


class ExamListingResponse(StrictModel):
    """The safe, existing exam fields returned to HR for each listing row."""

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: int
    name: str
    status: ExamStatus
    duration_minutes: int
    available_from: datetime
    available_until: datetime
