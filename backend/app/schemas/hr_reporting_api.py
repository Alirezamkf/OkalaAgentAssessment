"""Strict request/response schemas for the HR reporting API (Issue #55)."""

from typing import Any

from pydantic import ConfigDict, Field, StrictInt, StrictStr, model_validator

from app.schemas.base import StrictModel


class HRReportingRequest(StrictModel):
    query: StrictStr = Field(min_length=1, max_length=4000)
    exam_id: StrictInt | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def non_blank_query(self):
        if not self.query.strip():
            raise ValueError("query must not be blank")
        return self


class HRReportingResponse(StrictModel):
    category: str | None
    result: dict[str, Any] | None
    explanation: StrictStr
    related_attempt_ids: list[StrictInt] = Field(default_factory=list)

    model_config = ConfigDict(extra="forbid")
