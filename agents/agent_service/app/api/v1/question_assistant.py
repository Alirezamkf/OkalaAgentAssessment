"""HTTP endpoint for the HR question assistant chat."""

from fastapi import APIRouter, Depends, Request

from app.api.dependencies.llm_provider import get_llm_provider
from app.core.correlation import request_correlation_id
from app.integrations.llm.protocol import LLMProvider
from app.schemas.question_assistant import QuestionAssistantInput, QuestionAssistantOutput
from app.services.workflows.question_assistant import handle_question_assistant_chat


router = APIRouter()


@router.post("/question-assistant", response_model=QuestionAssistantOutput)
async def question_assistant_chat(
    payload: QuestionAssistantInput,
    request: Request,
    provider: LLMProvider = Depends(get_llm_provider),
) -> QuestionAssistantOutput:
    return await handle_question_assistant_chat(
        payload,
        provider=provider,
        correlation_id=request_correlation_id(request),
    )