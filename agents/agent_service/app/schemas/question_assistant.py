"""Question assistant conversation request and response contract.

The frontend owns conversation history for the MVP; nothing here is stored.
Only ``user`` and ``assistant`` roles are accepted: the system instructions
live exclusively in the Agent Service prompt, never in the request.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator


QUESTION_ASSISTANT_MESSAGE_MAX_LENGTH = 8000
QUESTION_ASSISTANT_HISTORY_MAX_MESSAGES = 24
QUESTION_ASSISTANT_HISTORY_MAX_TOTAL_LENGTH = 24000
QUESTION_ASSISTANT_ANSWER_MAX_LENGTH = 16000


class QuestionAssistantMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: StrictStr = Field(min_length=1, max_length=QUESTION_ASSISTANT_MESSAGE_MAX_LENGTH)

    @field_validator("content")
    @classmethod
    def reject_blank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class QuestionAssistantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[QuestionAssistantMessage] = Field(
        min_length=1, max_length=QUESTION_ASSISTANT_HISTORY_MAX_MESSAGES
    )

    @field_validator("messages")
    @classmethod
    def require_latest_user_message(cls, value: list[QuestionAssistantMessage]) -> list[QuestionAssistantMessage]:
        if value[-1].role != "user":
            raise ValueError("the latest message must come from the user")
        return value

    @field_validator("messages")
    @classmethod
    def enforce_total_size(
        cls, value: list[QuestionAssistantMessage]
    ) -> list[QuestionAssistantMessage]:
        """Enforce the whole-conversation cap the field limits cannot express."""
        if sum(len(message.content) for message in value) > QUESTION_ASSISTANT_HISTORY_MAX_TOTAL_LENGTH:
            raise ValueError("conversation history is too large")
        return value


class QuestionAssistantOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: StrictStr = Field(min_length=1, max_length=QUESTION_ASSISTANT_ANSWER_MAX_LENGTH)

    @field_validator("answer")
    @classmethod
    def reject_blank_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("answer must not be blank")
        return value