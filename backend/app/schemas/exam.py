"""Pydantic contracts for exam configuration: creation, update, and response.

The rules encoded here come from the approved PRD:

* FR-04 (page 6): the duration is an integer from 20 through 25 minutes and
  defaults to 25.
* FR-08 (page 7): the availability window must end strictly after it starts.
* FR-10 (page 7): HR supplies both ends of the availability window.
* FR-01 (page 6): before the first ``In Progress`` attempt HR may change the
  questions, the duration, and the availability window. The name is not in
  that list, so it is deliberately absent from the update contract.
* Section 5.1.2 (page 4) and 6.1 (page 5): an exam is created in ``Created``
  status. The initial status is owned by the ORM and the database, never by a
  client payload.

``Asia/Tehran`` is a display and export timezone (FR-26, DD-18), not an input
requirement, so these contracts require timezone-aware timestamps and preserve
whatever offset the caller supplied.

The PRD never specifies an exam name. The name constraint and its
normalization come from the existing ``Exam`` ORM model and the existing
``normalize_exam_name`` helper, which this module reuses rather than
reimplementing.
"""

from datetime import datetime
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from app.models.exam import ExamStatus
from app.schemas.base import StrictModel
from app.services.exam_name import normalize_exam_name

MIN_DURATION_MINUTES = 20
MAX_DURATION_MINUTES = 25
DEFAULT_DURATION_MINUTES = 25

# ``StrictInt`` rejects bool, float, and numeric strings, so only a real integer
# reaches the range check. FR-04 allows integer minutes only.
DurationMinutes = Annotated[
    StrictInt,
    Field(ge=MIN_DURATION_MINUTES, le=MAX_DURATION_MINUTES),
]
ExamTemplateId = Annotated[StrictInt, Field(gt=0)]


def _require_timezone_aware(value: datetime, label: str) -> datetime:
    """Reject naive timestamps so an offset is never guessed at the boundary."""

    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return value


def _require_ordered_window(available_from: datetime, available_until: datetime) -> None:
    """FR-08: the availability window must end strictly after it starts."""

    if available_until <= available_from:
        raise ValueError("available_until must be later than available_from")


class ExamCreateRequest(StrictModel):
    """HR payload for creating an exam.

    ``exam_template_id`` identifies the source template. ``id``, ``status``,
    and ``created_by_hr_user_id`` remain system-managed and are not accepted.
    ``StrictModel`` forbids extras, so a client that supplies those fields is
    rejected instead of silently ignored.
    """

    # No length constraint here: ``normalize_exam_name`` is the single source of
    # truth for the 200-character limit and for rejecting blank names, and it
    # measures the normalized value rather than the raw one.
    name: str
    exam_template_id: ExamTemplateId
    duration_minutes: DurationMinutes = DEFAULT_DURATION_MINUTES
    available_from: datetime
    available_until: datetime

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        """Trim and collapse whitespace, then enforce the ORM name rules."""

        return normalize_exam_name(value)

    @field_validator("available_from")
    @classmethod
    def available_from_must_be_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value, "available_from")

    @field_validator("available_until")
    @classmethod
    def available_until_must_be_timezone_aware(cls, value: datetime) -> datetime:
        return _require_timezone_aware(value, "available_until")

    @model_validator(mode="after")
    def window_must_be_ordered(self) -> Self:
        _require_ordered_window(self.available_from, self.available_until)
        return self


class ExamUpdateRequest(StrictModel):
    """HR payload for a partial exam configuration update.

    Only the fields FR-01 authorizes before the first ``In Progress`` attempt
    are present: duration and the availability window. ``name`` is excluded
    because renaming is not authorized by the approved PRD, and ``status``,
    ``id``, ``created_by_hr_user_id``, and ``exam_template_id`` are excluded
    because they are system-managed.

    Callers must persist with ``model_dump(exclude_unset=True)`` so an omitted
    field is left untouched instead of being written back as ``None``.
    """

    duration_minutes: DurationMinutes | None = None
    available_from: datetime | None = None
    available_until: datetime | None = None

    @field_validator("available_from")
    @classmethod
    def available_from_must_be_timezone_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _require_timezone_aware(value, "available_from")

    @field_validator("available_until")
    @classmethod
    def available_until_must_be_timezone_aware(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return _require_timezone_aware(value, "available_until")

    @model_validator(mode="after")
    def supplied_fields_must_not_be_null(self) -> Self:
        """Keep "omitted" and "explicitly null" distinct.

        Every updatable column is ``NOT NULL`` in the ORM and the database, so
        an explicit ``null`` could only fail later as an integrity error. It is
        rejected here instead.
        """

        for field_name in self.model_fields_set:
            if getattr(self, field_name) is None:
                raise ValueError(f"{field_name} must not be null")
        return self

    @model_validator(mode="after")
    def window_must_be_ordered_when_both_supplied(self) -> Self:
        """FR-08 applies when the payload carries both ends of the window.

        A single supplied timestamp is accepted: the update service compares it
        against the other value already persisted for the exam, which this
        contract cannot see.
        """

        if self.available_from is not None and self.available_until is not None:
            _require_ordered_window(self.available_from, self.available_until)
        return self


class ExamResponse(StrictModel):
    """Exam configuration as returned to HR.

    The field set mirrors the ``Exam`` ORM columns that are safe to expose.
    Questions, options, answer keys, and scores live in other tables and are
    never reachable from this contract.
    """

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: int
    name: str
    exam_template_id: int | None
    duration_minutes: int
    available_from: datetime
    available_until: datetime
    status: ExamStatus


class ExamCreateResponse(BaseModel):
    """Exam creation response that exposes the backend-selected final name."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str = Field(min_length=1, max_length=200)
