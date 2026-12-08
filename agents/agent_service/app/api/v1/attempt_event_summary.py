"""HTTP endpoint for the AI-FR-01 Attempt Event Summary workflow."""

from fastapi import APIRouter, Depends, Request

from app.api.dependencies.llm_provider import get_llm_provider
from app.core.correlation import request_correlation_id
from app.integrations.llm.protocol import LLMProvider
from app.schemas.attempt_event_summary import (
    AttemptEventSummaryInput,
    AttemptEventSummaryOutput,
)
from app.services.workflows.attempt_event_summary import (
    handle_attempt_event_summary,
)


router = APIRouter()


@router.post(
    "/attempt-event-summary",
    response_model=AttemptEventSummaryOutput,
)
async def attempt_event_summary(
    payload: AttemptEventSummaryInput,
    request: Request,
    provider: LLMProvider = Depends(get_llm_provider),
) -> AttemptEventSummaryOutput:
    """Validate and delegate an event summary request to its workflow handler."""

    return await handle_attempt_event_summary(
        payload,
        provider=provider,
        correlation_id=request_correlation_id(request),
    )
