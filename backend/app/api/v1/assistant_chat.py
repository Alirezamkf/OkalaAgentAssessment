"""Authenticated stateless assistant chat endpoint."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi import Header
from sqlalchemy.orm import Session

from app.api.dependencies.agent_client import get_agent_service_client
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.integrations.agents.agent_client import (
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.schemas.assistant_chat import AssistantChatRequest, AssistantChatResponse
from app.services.hr_reporting_orchestrator import (
    HRReportingAccessDeniedError,
    HRReportingExamNotFoundError,
    prepare_hr_reporting,
)
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.user_session import AuthenticatedUser, validate_user_session


router = APIRouter(prefix="/api/v1/assistant", tags=["assistant"])
_ALLOWED_ROLES = {HRRole.HR.value, HRRole.HR_ADMIN.value, HRRole.HR_MANAGEMENT.value}


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _authenticated_hr_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    if authorization is None:
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise _unauthorized()
    try:
        identity = validate_user_session(db, token)
    except HRAuthenticationError:
        raise _unauthorized() from None
    if identity.role not in _ALLOWED_ROLES:
        raise _unauthorized()
    return identity


@router.post("/chat", response_model=AssistantChatResponse)
async def assistant_chat(
    payload: AssistantChatRequest,
    identity: AuthenticatedUser = Depends(_authenticated_hr_user),
    db: Session = Depends(get_db),
    client: AgentServiceClient = Depends(get_agent_service_client),
) -> AssistantChatResponse:
    try:
        preparation = prepare_hr_reporting(
            db,
            message=payload.message,
            exam_id=payload.exam_id,
            identity=identity,
        )
    except HRReportingExamNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exam not found",
        ) from None
    except HRReportingAccessDeniedError:
        raise _unauthorized() from None

    if preparation.reporting_input is None:
        if preparation.controlled_message is None:
            raise RuntimeError("HR reporting preparation has no result")
        return AssistantChatResponse(answer=preparation.controlled_message)

    try:
        result = await client.hr_reporting(preparation.reporting_input)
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
    return AssistantChatResponse(
        answer=result.explanation,
        report_attempt_ids=list(preparation.report_attempt_ids),
    )
