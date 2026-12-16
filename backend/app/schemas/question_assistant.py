"""Backend request and response schemas for the HR question assistant chat.

The conversation history is supplied with every request and never persisted.
Only ``user`` and ``assistant`` roles are accepted; system instructions live
exclusively in the Agent Service prompt.
"""

from typing import Literal

from pydantic import Field, StrictStr, field_validator

from app.schemas.base import StrictModel


QUESTION_ASSISTANT_MESSAGE_MAX_LENGTH = 8000
QUESTION_ASSISTANT_HISTORY_MAX_MESSAGES = 24
QUESTION_ASSISTANT_HISTORY_MAX_TOTAL_LENGTH = 24000


class QuestionAssistantMessage(StrictModel):
    role: Literal["user", "assistant"]
    content: StrictStr = Field(
        min_length=1, max_length=QUESTION_ASSISTANT_MESSAGE_MAX_LENGTH
    )

    @field_validator("content")
    @classmethod
    def reject_blank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class QuestionAssistantRequest(StrictModel):
    messages: list[QuestionAssistantMessage] = Field(
        min_length=1, max_length=QUESTION_ASSISTANT_HISTORY_MAX_MESSAGES
    )

    @field_validator("messages")
    @classmethod
    def require_latest_user_message(
        cls, value: list[QuestionAssistantMessage]
    ) -> list[QuestionAssistantMessage]:
        if value[-1].role != "user":
            raise ValueError("the latest message must come from the user")
        return value

    @field_validator("messages")
    @classmethod
    def enforce_total_size(
        cls, value: list[QuestionAssistantMessage]
    ) -> list[QuestionAssistantMessage]:
        if sum(len(message.content) for message in value) > QUESTION_ASSISTANT_HISTORY_MAX_TOTAL_LENGTH:
            raise ValueError("conversation history is too large")
        return value


class QuestionAssistantResponse(StrictModel):
    answer: StrictStr = Field(min_length=1, max_length=16000)

    @field_validator("answer")
    @classmethod
    def reject_blank_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("answer must not be blank")
        return value