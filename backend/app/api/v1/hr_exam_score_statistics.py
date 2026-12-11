"""Authenticated HR access to deterministic exam score statistics (Issue #46)."""

import json
from decimal import Decimal
from typing import Annotated, Union

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import Field
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.integrations.agents.hr_reporting_contracts import (
    ExamScoreStatisticsAvailable,
    ExamScoreStatisticsEmpty,
)
from app.models.exam import Exam
from app.services.exam_score_statistics import load_exam_score_statistics
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-exam-score-statistics"])

ExamScoreStatisticsResponse = Annotated[
    Union[ExamScoreStatisticsAvailable, ExamScoreStatisticsEmpty],
    Field(discriminator="state"),
]


def _encode_json(value: object) -> str:
    """Encode the service payload while keeping Decimal values JSON numbers.

    Pydantic's default Decimal serializer emits strings, while converting to a
    float would lose the service's exact score precision. This small recursive
    encoder handles the service's primitive payload without either conversion.
    """

    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("statistics must contain finite scores")
        return format(value, "f")
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{json.dumps(key)}:{_encode_json(item)}" for key, item in value.items()
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_encode_json(item) for item in value) + "]"
    return json.dumps(value, allow_nan=False, separators=(",", ":"))


@router.get(
    "/exams/{exam_id}/score-statistics",
    response_model=ExamScoreStatisticsResponse,
)
def get_exam_score_statistics(
    exam_id: int,
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Return Issue #43-compatible statistics for an existing exam.

    All persisted HR roles share assessment permissions. The shared
    ``get_authenticated_hr`` dependency enforces that policy; this handler adds
    no creator or per-exam authorization rule. Statistical eligibility and
    aggregation remain solely in the existing Backend service.
    """

    if db.get(Exam, exam_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exam not found",
        )

    payload = load_exam_score_statistics(db, exam_id).as_payload()
    return Response(
        content=_encode_json(payload),
        media_type="application/json",
    )
