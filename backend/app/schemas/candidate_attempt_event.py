"""Candidate-authenticated browser-event input contract."""

from datetime import datetime
from enum import Enum
from uuid import UUID

from pydantic import Field

from app.schemas.base import StrictModel


class CandidateBrowserEventType(str, Enum):
    TAB_HIDDEN = "TabHidden"
    TAB_VISIBLE = "TabVisible"
    COPY_ATTEMPT = "CopyAttempt"
    PASTE_ATTEMPT = "PasteAttempt"
    IDLE = "Idle"


class CandidateAttemptEventRequest(StrictModel):
    token: str = Field(repr=False)
    session_id: UUID
    session_generation: int = Field(ge=1)
    event_id: UUID
    event_type: CandidateBrowserEventType
    idle_ended: bool = False

    def __repr_args__(self):
        for name, value in super().__repr_args__():
            if name != "token":
                yield name, value


class CandidateAttemptEventResponse(StrictModel):
    accepted: bool
    event_id: UUID
    event_type: CandidateBrowserEventType
    occurred_at: datetime | None
    duration_seconds: int | None
