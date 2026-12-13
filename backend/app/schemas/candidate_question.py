"""Candidate-facing question and option contracts.

These schemas are deliberately separate from the HR schemas in
``exam_template_question.py``. Per FR-03 and FR-13 of the approved PRD, a
candidate never receives the answer key, correctness flags, question scores,
or exam-template metadata. Only the question text, the optional image
reference, and the option text/position are representable here.

Delivery of an image is still gated by the PRD rule that a candidate sees it
only after their attempt has validly entered ``In Progress``. That
authorization is enforced by the future candidate-facing API, not by this
schema.
"""

from typing import Annotated

from pydantic import Field, PositiveInt, field_validator

from app.schemas.base import StrictModel

IMAGE_REFERENCE_MAX_LENGTH = 500


class CandidateQuestionOption(StrictModel):
    """One option as shown to a candidate: no correctness flag."""

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: PositiveInt
    option_text: str
    position: PositiveInt


class CandidateQuestion(StrictModel):
    """A question as shown to a candidate during a started attempt.

    Carries no score, no answer key, no correctness flag, and no template or
    exam metadata.
    """

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: PositiveInt
    question_text: str
    image_reference: Annotated[
        str | None,
        Field(max_length=IMAGE_REFERENCE_MAX_LENGTH),
    ] = None
    position: PositiveInt
    # Candidate's own persisted selection; never an answer-key field.
    selected_option_id: PositiveInt | None = None
    options: list[CandidateQuestionOption]

    @field_validator("image_reference")
    @classmethod
    def validate_image_reference(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            raise ValueError("Question image reference must not be blank")
        return value
