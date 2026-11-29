"""HR-owned ExamTemplate question creation and authorized HR response schemas.

Questions are always created in the context of an ExamTemplate. Template
ownership is supplied by the surrounding workflow (the route/service that
creates the question), never by a client-supplied identifier in this body.
"""

from typing import Annotated, Self

from pydantic import Field, PositiveInt, field_validator, model_validator

from app.schemas.base import StrictModel

MIN_OPTIONS = 2
MAX_OPTIONS = 6
IMAGE_REFERENCE_MAX_LENGTH = 500


def _non_empty_text(value: str, label: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{label} must not be blank")
    return value


def _validate_image_reference(value: str | None) -> str | None:
    """Keep the image reference an opaque string, never a path or URL.

    The ``image_reference`` columns are ``String(500)``. An opaque storage
    identifier from Issue #196 is a plain string; no filesystem path, public
    URL, or provider detail is part of this contract.
    """

    if value is None:
        return None
    return _non_empty_text(value, "Question image reference")


class TemplateQuestionOptionCreate(StrictModel):
    """One HR-provided answer option for a template question."""

    option_text: str = Field(min_length=1, max_length=4000)
    position: PositiveInt
    is_correct: bool

    @field_validator("option_text")
    @classmethod
    def normalize_option_text(cls, value: str) -> str:
        return _non_empty_text(value, "Option text")


class ExamTemplateQuestionCreate(StrictModel):
    """Body for creating a question inside a specific ExamTemplate.

    The target ``exam_template_id`` is intentionally absent: the surrounding
    HR workflow owns that association. Invalid option collections are rejected
    here, before any persistence can occur.
    """

    question_text: str = Field(min_length=1, max_length=10000)
    score: PositiveInt
    image_reference: Annotated[
        str | None,
        Field(max_length=IMAGE_REFERENCE_MAX_LENGTH),
    ] = None
    position: PositiveInt
    options: list[TemplateQuestionOptionCreate] = Field(
        min_length=MIN_OPTIONS, max_length=MAX_OPTIONS
    )

    @field_validator("question_text")
    @classmethod
    def normalize_question_text(cls, value: str) -> str:
        return _non_empty_text(value, "Question text")

    @field_validator("image_reference")
    @classmethod
    def validate_image_reference(cls, value: str | None) -> str | None:
        return _validate_image_reference(value)

    @model_validator(mode="after")
    def require_exactly_one_correct_option(self) -> Self:
        if sum(option.is_correct for option in self.options) != 1:
            raise ValueError("Exactly one option must be correct")
        return self


class TemplateQuestionOptionResponse(StrictModel):
    """Authorized HR view of a template option, including correctness."""

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: PositiveInt
    option_text: str
    position: PositiveInt
    is_correct: bool


class ExamTemplateQuestionResponse(StrictModel):
    """Authorized HR view of a template question and its answer key."""

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: PositiveInt
    question_text: str
    score: PositiveInt
    image_reference: str | None = None
    position: PositiveInt
    options: list[TemplateQuestionOptionResponse]
