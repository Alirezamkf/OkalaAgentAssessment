"""Authenticated HR question assistant chat endpoint.

Stateless: the conversation travels with each request and is never stored.
Authentication reuses the shared HR session dependency; the conversation is
forwarded to the Agent Service through the dedicated question assistant client,
which reuses the shared ``AgentServiceClient`` transport.
"""

from fastapi import APIRouter, Depends, HTTPException

from app.route_registry import RegisteredRoute, register_routes
from app.api.dependencies.agent_client import get_agent_service_client
from app.api.dependencies.hr_auth import get_authenticated_hr
from app.integrations.agents.agent_client import (
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.integrations.agents.question_assistant_client import chat_question_assistant
from app.schemas.question_assistant import (
    QuestionAssistantRequest,
    QuestionAssistantResponse,
)


router = APIRouter(prefix="/api/v1/question-assistant", tags=["question-assistant"])


# This feature owns its own route approval. Registering here is the only step
# needed to make the retention/security guard aware of these routes; no central
# module is edited, and nothing is discovered implicitly.
register_routes(
    "app.api.v1.question_assistant",
    (
        RegisteredRoute(
            path="/api/v1/question-assistant/chat",
            justification=(
                "HR question assistant chat: authenticated HR roles only; forwards the "
                "frontend-held conversation to the Agent Service and returns one text "
                "suggestion. It stores nothing, reads no database row, and exposes no "
                "candidate, exam, question, answer, key, score, recording, or retention data."
            ),
        ),
    ),
)


@router.post("/chat", response_model=QuestionAssistantResponse)
async def question_assistant_chat(
    payload: QuestionAssistantRequest,
    _actor=Depends(get_authenticated_hr),
    client: AgentServiceClient = Depends(get_agent_service_client),
) -> QuestionAssistantResponse:
    conversation = [
        {"role": message.role, "content": message.content}
        for message in payload.messages
    ]
    try:
        answer = await chat_question_assistant(client, conversation)
    except AgentServiceTimeoutError:
        raise HTTPException(status_code=504, detail="Agent Service request timed out.") from None
    except AgentServiceResponseError:
        raise HTTPException(status_code=502, detail="Agent Service returned an invalid response.") from None
    except AgentServiceHTTPError as exc:
        if exc.http_status_code == 504:
            raise HTTPException(status_code=504, detail="Agent Service request timed out.") from None
        raise HTTPException(status_code=502, detail="Agent Service could not complete the request.") from None
    except (AgentServiceUnavailableError, AgentServiceAuthenticationNotConfiguredError):
        raise HTTPException(status_code=502, detail="Agent Service could not complete the request.") from None
    return QuestionAssistantResponse(answer=answer)