"""ExamTemplate management contracts: creation, partial update, and HR responses.

An ``ExamTemplate`` is the reusable source of question content. This module
defines only the HTTP boundary for managing the template record itself: it
performs no persistence, owns no transaction, and touches no ORM model.

PRD position
------------
The approved PRD does not describe a reusable template as a product concept.
Templates are the architectural layer introduced by Issues #12/#13 and confirmed
as the reusable question source by Issue #338. The PRD therefore supplies no
template-specific field rules, and this contract invents none: it enforces only
what the existing ``exam_templates`` columns already require, namely a non-empty
name that fits ``String(200)`` and an optional free-text description.

Creator identity
----------------
``created_by_hr_user_id`` is deliberately absent from both request contracts.
``StrictModel`` forbids unknown fields, so a payload that tries to set the
creator, the primary key, or a timestamp is rejected with a 422 rather than being
trusted or silently ignored. The creator is taken from the authenticated session
by the service.

Omission, null, and replacement
-------------------------------
``ExamTemplateUpdate`` follows the same three-state convention as
``ExamUpdateRequest`` and ``ExamTemplateQuestionUpdate``:

* omitted: the field is absent from ``model_fields_set`` and the persisted value
  is left untouched;
* explicit ``null``: rejected for ``name``, which is NOT NULL in the ORM and the
  database, because it could only fail later as an integrity error;
* supplied value: replaces the persisted value.

``description`` is the one exception. Its column is nullable, so an explicit
``null`` is a meaningful instruction to clear it, and a blank or whitespace-only
value is normalized to ``null`` rather than being stored as an empty string.
"""

from datetime import datetime
from typing import Annotated, Self

from pydantic import Field, field_validator, model_validator

from app.schemas.base import StrictModel

#: Matches ``ExamTemplate.name`` (``String(200)``) and the database check
#: constraint ``ck_exam_templates_name_not_empty``.
NAME_MAX_LENGTH = 200


def _normalize_name(value: str) -> str:
    """Trim a template name and reject one that is blank after trimming.

    The database check constraint only requires ``length(name) >= 1``, which a
    single space satisfies. Trimming here is what makes that constraint mean
    "not blank" rather than "not the empty string".
    """

    value = value.strip()
    if not value:
        raise ValueError("Template name must not be blank")
    return value


def _normalize_description(value: str | None) -> str | None:
    """Trim a description and collapse a blank one to ``null``.

    ``description`` is optional and its column is nullable, so an empty string
    carries no meaning the database can act on. Storing ``null`` keeps "no
    description" a single representation instead of two.
    """

    if value is None:
        return None
    value = value.strip()
    return value or None


class ExamTemplateCreate(StrictModel):
    """HR payload for creating a reusable exam template.

    ``created_by_hr_user_id``, ``id``, ``created_at``, and ``updated_at`` are
    system-managed and are not accepted: ``StrictModel`` forbids extras, so a
    client that supplies them is rejected instead of being trusted.
    """

    name: str = Field(min_length=1, max_length=NAME_MAX_LENGTH)
    description: str | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return _normalize_name(value)

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        return _normalize_description(value)


class ExamTemplateUpdate(StrictModel):
    """HR payload for a partial update of one exam template.

    Every field is optional, so an empty payload is valid and produces
    ``model_fields_set == set()``. Whether an empty update is a no-op or a
    rejection is a service decision; this contract only guarantees that an empty
    payload is distinguishable from one that supplies values.

    Callers must persist with ``model_dump(exclude_unset=True)`` so an omitted
    field is left untouched instead of being written back as ``None``.

    Only ``name`` and ``description`` are declared. The creator, the primary key,
    and the timestamps are not updatable through this contract, and the service
    refuses them independently, so there is no path by which a caller can rewrite
    ownership.
    """

    name: Annotated[str, Field(min_length=1, max_length=NAME_MAX_LENGTH)] | None = None
    description: str | None = None

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _normalize_name(value)

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        return _normalize_description(value)

    @model_validator(mode="after")
    def supplied_name_must_not_be_null(self) -> Self:
        """Keep "omitted" and "explicitly null" distinct for ``name``.

        ``name`` is NOT NULL in the ORM and the database, so an explicit ``null``
        could only fail later as an integrity error. It is rejected here.

        ``description`` is nullable, so an explicit ``null`` is a meaningful
        instruction to clear it and is allowed through.
        """

        if "name" in self.model_fields_set and self.name is None:
            raise ValueError("name must not be null")
        return self


class ExamTemplateResponse(StrictModel):
    """Authorized HR view of one exam template.

    ``question_count`` is counted from the persisted ``exam_template_questions``
    rows for the template, never from a stored counter and never from a
    relationship that a caller could have left stale.

    ``created_by_hr_user_id`` is the recorded creator. It is returned so HR can
    identify ownership, and it is read-only: no request contract accepts it.
    """

    model_config = StrictModel.model_config | {"from_attributes": True}

    id: int
    name: str
    description: str | None
    created_by_hr_user_id: int
    created_at: datetime
    updated_at: datetime
    question_count: int = Field(ge=0)


class ExamTemplateListResponse(StrictModel):
    """One page of exam templates plus the total available.

    The envelope mirrors ``HRAccountListResponse``, the only paginated listing
    contract in this backend, so a client reads ``items``, ``total``, ``page``,
    and ``page_size`` the same way for both. ``total`` counts every template, not
    just the page, so a caller can compute the page count.
    """

    items: list[ExamTemplateResponse]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
