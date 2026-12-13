"""Request and response contracts for question-image upload and retrieval.

Two contracts live here, one per audience.

``QuestionImageUploadResponse`` is HR-facing. It carries the opaque
``image_reference`` that ``ExamTemplateQuestionCreate.image_reference`` accepts,
plus the retrieval path for that reference. It carries no filename, no storage
path, no content type, and no size: none of those are part of the question
contract, and a client that learns them learns something about the server's
internals for no product reason.

``CandidateQuestionImageRequest`` is candidate-facing. It carries the invitation
bearer token and nothing else. The token is the only credential a candidate has,
and the image reference travels in the URL path, so the body has no field a
client could use to name a candidate, an invitation, an attempt, or a question.
``extra="forbid"`` makes that mechanical: a payload that tries is a 422 before
any handler runs.
"""

from pydantic import Field, field_validator, StrictInt
from typing import Annotated
from uuid import UUID

from app.schemas.base import StrictModel

# Mirrors the ``String(500)`` column that stores a question's image reference.
IMAGE_REFERENCE_MAX_LENGTH = 500


class QuestionImageUploadResponse(StrictModel):
    """The opaque reference an HR caller attaches to a question."""

    image_reference: str
    image_url: str


class CandidateQuestionImageRequest(StrictModel):
    """The invitation bearer token, and no other candidate-supplied field.

    Blank or whitespace-only tokens are malformed requests (422). The
    authorization service keeps its own defensive invalid-token guard for direct
    callers, exactly as ``InvitationValidationRequest`` does.
    """

    token: str = Field(min_length=1, max_length=1024)
    session_id: UUID
    session_generation: Annotated[StrictInt, Field(ge=1)]

    @field_validator("token")
    @classmethod
    def token_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Token must not be blank")
        return value
