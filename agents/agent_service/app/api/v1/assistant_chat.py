"""HTTP endpoint for stateless assistant chat."""

from fastapi import APIRouter, Depends, Request

from app.api.dependencies.llm_provider import get_llm_provider
from app.core.correlation import request_correlation_id
from app.integrations.llm.protocol import LLMProvider
from app.schemas.assistant_chat import AssistantChatInput, AssistantChatOutput
from app.services.workflows.assistant_chat import handle_assistant_chat


router = APIRouter()


@router.post("/assistant-chat", response_model=AssistantChatOutput)
async def assistant_chat(
    payload: AssistantChatInput,
    request: Request,
    provider: LLMProvider = Depends(get_llm_provider),
) -> AssistantChatOutput:
    return await handle_assistant_chat(
        payload,
        provider=provider,
        correlation_id=request_correlation_id(request),
    )
