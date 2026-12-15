"""Public, privacy-safe response contract for invitation token validation."""

from datetime import datetime
from enum import Enum

from pydantic import field_validator
from pydantic import Field, StrictInt
from typing import Annotated
from uuid import UUID

from app.schemas.base import StrictModel


class InvitationValidationRequest(StrictModel):
    """Candidate-supplied invitation bearer token.

    The token is the only credential accepted by the validation endpoint. No
    candidate id, candidate code, exam id, or other browser-supplied identifier
    is part of this contract.

    Blank or whitespace-only values are malformed requests (422); the service
    keeps its own defensive invalid-token guard for direct callers.
    """

    token: str

    @field_validator("token")
    @classmethod
    def token_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Token must not be blank")
        return value


class CandidateSessionRequest(InvitationValidationRequest):
    session_id: UUID
    session_generation: Annotated[StrictInt, Field(ge=1)]


class InvitationValidationOutcome(str, Enum):
    """Distinguishable results of validating an invitation bearer token."""

    INVALID_TOKEN = "Invalid Token"
    NOT_YET_ACTIVE = "Not Yet Active"
    EXPIRED = "Expired"
    CANCELLED = "Cancelled"
    ELIGIBLE = "Eligible"
    IN_PROGRESS = "In Progress"
    TERMINAL_ATTEMPT = "Terminal Attempt"


class InvitationValidationResponse(StrictModel):
    """Candidate-facing validation result.

    Deliberately contains no candidate identifiers or contact details, no exam,
    invitation or attempt database IDs, no token or digest, no questions,
    options, answers or scores. Only scheduling metadata needed by a candidate
    is exposed, and it is absent entirely for an invalid token so that the
    response cannot reveal whether a candidate or exam exists.

    ``has_phone`` / ``has_email`` are *availability* flags, never values: they
    tell the Frontend which identity field to render for this invitation and
    carry no part of the registered phone number or email address. They are
    populated only for the outcomes that let a candidate proceed to identity
    verification (``Eligible`` and ``In Progress``) and stay ``None`` for every
    refusal, so an invalid, expired, cancelled or not-yet-active link cannot be
    used to probe which contact details HR recorded.
    """

    outcome: InvitationValidationOutcome
    exam_name: str | None = None
    exam_duration_minutes: int | None = None
    exam_available_from: datetime | None = None
    exam_available_until: datetime | None = None
    invitation_expires_at: datetime | None = None
    attempt_deadline_at: datetime | None = None
    has_phone: bool | None = None
    has_email: bool | None = None
