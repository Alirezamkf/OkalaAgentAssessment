"""Partial-update contract for a template question and its options (Issue #69).

A template question is reusable content owned by exactly one ``ExamTemplate``.
This module defines only the HR update payload: it performs no persistence, owns
no transaction, and touches no ORM model.

PRD position
------------
FR-02 (page 6) governs question content: a question is multiple-choice with a
single answer, its text is mandatory, its image is optional and PNG/JPEG only,
it carries 2 to 6 text options, exactly one option is correct, and the score is
a positive integer. Every one of those rules is enforced here for a replacement
option collection.

The PRD does not describe a reusable template, and it does not define a question
``position`` field: FR-05 (page 6) says question order is randomized per attempt
and then fixed. ``position`` is therefore an existing architectural contract
from Issue #12, not a PRD requirement, so this schema preserves its established
positive-integer constraint without inventing product semantics for it.

Omission, null, and replacement
-------------------------------
Three states are deliberately distinct, following ``ExamUpdateRequest``:

* omitted: the field is absent from ``model_fields_set``, and the caller must
  leave the persisted value untouched;
* explicit ``null``: rejected for every NOT NULL column, because it could only
  fail later as an integrity error;
* supplied value: replaces the persisted value.

``image_reference`` is the one exception. Its column is nullable, so an explicit
``null`` is meaningful and accepted: it clears the image. Omission still leaves
it untouched. That asymmetry is a property of the columns, not a preference.

``options`` is a complete replacement when supplied, never an option-level
patch: the persisted collection is replaced wholesale. An omitted ``options``
stays ``None`` and must never be read as an empty replacement, which is why the
field defaults to ``None`` and an explicitly supplied empty list is rejected by
the two-option minimum.

Template ownership
------------------
There is no ``exam_template_id`` field. ``StrictModel`` forbids unknown fields,
so a payload that tries to move the question to another template, or to set a
system-managed column such as ``id`` or ``created_at``, is rejected rather than
silently ignored.
"""

from typing import Annotated, Self

from pydantic import Field, StrictBool, StrictInt, field_validator, model_validator

from app.schemas.base import StrictModel

# The blank-text and image-reference rules are shared with the Issue #67
# creation contract rather than restated here. Two definitions of "non-empty
# text" would drift, and a question that is valid on creation but invalid on
# update (or the reverse) would be a defect. These are sibling contracts in the
# same package, so the helpers are imported directly.
from app.schemas.exam_template_question import (
    IMAGE_REFERENCE_MAX_LENGTH,
    MAX_OPTIONS,
    MIN_OPTIONS,
    _non_empty_text,
    _validate_image_reference,
)

# ``StrictInt`` rejects ``bool``, ``float``, and numeric strings, so a payload
# cannot smuggle ``True`` in as a score or a position. ``PositiveInt`` would
# accept all three: it is ``int`` with a ``gt=0`` bound, and ``bool`` is a
# subclass of ``int``, so ``True`` would arrive as ``1``.
StrictPositiveInt = Annotated[StrictInt, Field(gt=0)]


class TemplateQuestionOptionUpdate(StrictModel):
    """One option in a complete replacement collection.

    Every field is required, because a replacement collection describes the full
    option rather than patching an existing one.

    ``is_correct`` is ``StrictBool``, not ``bool``. In Pydantic's default lax
    mode ``1``, ``0``, ``"true"``, and ``"false"`` are all coerced to a Boolean,
    and a coerced ``"false"`` becomes ``True``. Since the exactly-one-correct
    rule counts truthy values, that coercion would let a payload that says
    "false" satisfy the rule. The strict type rejects it instead of guessing.
    """

    option_text: str = Field(min_length=1, max_length=4000)
    position: StrictPositiveInt
    is_correct: StrictBool

    @field_validator("option_text")
    @classmethod
    def normalize_option_text(cls, value: str) -> str:
        return _non_empty_text(value, "Option text")


class ExamTemplateQuestionUpdate(StrictModel):
    """HR payload for a partial update of one template question.

    Every field is optional, so an empty payload is valid and produces
    ``model_fields_set == set()``. Whether an empty update is a no-op or a
    rejection is a service decision; this contract only guarantees that an empty
    payload is distinguishable from one that supplies values.

    Callers must persist with ``model_dump(exclude_unset=True)`` so an omitted
    field is left untouched instead of being written back as ``None``.
    """

    question_text: Annotated[str, Field(min_length=1, max_length=10000)] | None = None
    score: StrictPositiveInt | None = None
    image_reference: Annotated[
        str,
        Field(max_length=IMAGE_REFERENCE_MAX_LENGTH),
    ] | None = None
    position: StrictPositiveInt | None = None
    options: Annotated[
        list[TemplateQuestionOptionUpdate],
        Field(min_length=MIN_OPTIONS, max_length=MAX_OPTIONS),
    ] | None = None

    @field_validator("question_text")
    @classmethod
    def normalize_question_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _non_empty_text(value, "Question text")

    @field_validator("image_reference")
    @classmethod
    def validate_image_reference(cls, value: str | None) -> str | None:
        return _validate_image_reference(value)

    @model_validator(mode="after")
    def supplied_fields_must_not_be_null(self) -> Self:
        """Keep "omitted" and "explicitly null" distinct.

        ``question_text``, ``score``, ``position``, and ``options`` are NOT NULL
        in the ORM and the database, so an explicit ``null`` for any of them
        could only fail later as an integrity error. It is rejected here.

        ``image_reference`` is nullable, so an explicit ``null`` is a meaningful
        instruction to clear the image and is allowed through.
        """

        for field_name in self.model_fields_set:
            if field_name == "image_reference":
                continue
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} must not be null")
        return self

    @model_validator(mode="after")
    def replacement_options_must_have_exactly_one_correct(self) -> Self:
        """FR-02 applies to a supplied replacement collection.

        An omitted ``options`` is ``None`` and is skipped: it means "preserve the
        persisted options", not "replace them with nothing". The two-option
        minimum already rejects an explicitly supplied empty list, so ``None``
        here can only mean omission.
        """

        if self.options is None:
            return self
        if sum(1 for option in self.options if option.is_correct) != 1:
            raise ValueError("Exactly one option must be correct")
        return self
