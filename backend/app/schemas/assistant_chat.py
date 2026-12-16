"""Backend request and response schemas for stateless assistant chat."""

from pydantic import Field, StrictInt, StrictStr, field_validator

from app.schemas.base import StrictModel


class AssistantChatRequest(StrictModel):
    message: StrictStr = Field(min_length=1, max_length=8000)
    exam_template_id: StrictInt | None = Field(default=None, gt=0)

    @field_validator("message")
    @classmethod
    def reject_blank_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("message must not be blank")
        return value


class AssistantChatResponse(StrictModel):
    answer: StrictStr = Field(min_length=1, max_length=16000)
    report_attempt_ids: list[StrictInt] = Field(default_factory=list)
    requires_exam_template_selection: bool = False
    agent_unavailable: bool = False

    @field_validator("answer")
    @classmethod
    def reject_blank_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("answer must not be blank")
        return value
