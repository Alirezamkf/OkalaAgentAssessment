"""HTTP endpoint for the AI-FR-04 HR reporting explanation workflow."""

from fastapi import APIRouter, Depends, Request

from app.api.dependencies.llm_provider import get_llm_provider
from app.core.correlation import request_correlation_id
from app.integrations.llm.protocol import LLMProvider
from app.schemas.hr_reporting import (
    NaturalLanguageReportingInput,
    NaturalLanguageReportingOutput,
)
from app.services.workflows.hr_reporting import handle_hr_reporting


router = APIRouter()


@router.post("/hr-reporting", response_model=NaturalLanguageReportingOutput)
async def hr_reporting(
    payload: NaturalLanguageReportingInput,
    request: Request,
    provider: LLMProvider = Depends(get_llm_provider),
) -> NaturalLanguageReportingOutput:
    """Validate and explain one supported Backend-calculated report result."""

    return await handle_hr_reporting(
        payload,
        provider=provider,
        correlation_id=request_correlation_id(request),
    )
