"""Authenticated stateless assistant chat endpoint."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi import Header
from pydantic import BaseModel, Field, StrictInt, StrictStr
import hmac
import os
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies.agent_client import get_agent_service_client
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.models.user import User
from app.services.telegram_linking import create_redis_client, resolve_telegram_user, unlink_user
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
    HRReportingInvalidScopeError,
    prepare_hr_reporting,
)
from app.services.attempt_status_counts import UnknownAttemptStatusError
from app.services.highest_event_count_report import UnknownReportedEventTypeError
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.user_session import AuthenticatedHR, AuthenticatedUser, validate_user_session
from app.services.exam_template_listing import list_exam_templates
from app.services.exam_template_question_creation import ExamTemplateAuthorizationError

router = APIRouter(prefix="/api/v1/assistant", tags=["assistant"])
_ALLOWED_ROLES = {HRRole.HR.value, HRRole.HR_ADMIN.value, HRRole.HR_MANAGEMENT.value}


class TelegramAssistantChatRequest(BaseModel):
    telegram_user_id: StrictInt = Field(gt=0)
    message: StrictStr = Field(min_length=1, max_length=8000)
    exam_template_id: StrictInt | None = Field(default=None, gt=0)


class TelegramTemplateListRequest(BaseModel):
    telegram_user_id: StrictInt = Field(gt=0)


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


def _resolve_telegram_hr(
    telegram_user_id: int,
    db: Session,
    service_secret: str | None,
) -> AuthenticatedUser:
    expected = os.getenv("TELEGRAM_BOT_SHARED_SECRET", "").strip()
    if not expected or not service_secret or not hmac.compare_digest(expected, service_secret):
        raise _unauthorized()

    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        raise HTTPException(status_code=503, detail="Telegram assistant unavailable")
    redis = create_redis_client(redis_url)
    try:
        user_id = resolve_telegram_user(redis, telegram_user_id)
        if user_id is None:
            raise _unauthorized()
        user = db.get(User, user_id)
        role = user.role.strip() if user and isinstance(user.role, str) else ""
        if user is None or role not in _ALLOWED_ROLES:
            unlink_user(redis, user_id)
            raise _unauthorized()
    finally:
        redis.close()
    return AuthenticatedUser(user=user, role=role, session=None)  # type: ignore[arg-type]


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
            exam_template_id=payload.exam_template_id,
            identity=identity,
        )
    except HRReportingExamNotFoundError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Exam template not found") from None
    except HRReportingAccessDeniedError:
        raise _unauthorized() from None
    except HRReportingInvalidScopeError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="exam_template_id is only valid for score statistics") from None
    except (SQLAlchemyError, UnknownAttemptStatusError, UnknownReportedEventTypeError):
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Report calculation failed") from None

    if preparation.reporting_input is None:
        if preparation.controlled_message is None:
            raise RuntimeError("HR reporting preparation has no result")
        return AssistantChatResponse(
            answer=preparation.controlled_message,
            requires_exam_template_selection=preparation.requires_exam_template_selection,
        )

    report_input = preparation.reporting_input.root
    try:
        result = await client.hr_reporting(preparation.reporting_input)
    except (AgentServiceTimeoutError, AgentServiceResponseError, AgentServiceHTTPError,
            AgentServiceUnavailableError, AgentServiceAuthenticationNotConfiguredError):
        return AssistantChatResponse(
            answer=_backend_explanation(report_input),
            report_attempt_ids=list(preparation.report_attempt_ids),
            agent_unavailable=True,
        )
    return AssistantChatResponse(answer=result.explanation, report_attempt_ids=list(preparation.report_attempt_ids))


def _backend_explanation(report) -> str:
    """Preserve authoritative calculated facts when Agent Service fails."""
    if report.result.state == "empty":
        return "برای این گزارش نتیجه‌ای در دسترس نیست."
    data = report.result.data
    if report.category == "attempt_counts_by_status":
        counts = "؛ ".join(f"{item.status.value}: {item.count}" for item in data.status_counts)
        return f"تعداد تلاش‌ها به تفکیک وضعیت: {counts}."
    if report.category == "exam_score_statistics":
        return (
            f"تعداد نمرات نهایی‌شده: {data.eligible_finalized_score_count}؛ "
            f"میانگین: {data.average_score}؛ کمینه: {data.minimum_score}؛ "
            f"بیشینه: {data.maximum_score}."
        )
    if report.category == "attempts_with_highest_event_count":
        return (
            f"بیشترین تعداد رخداد ثبت‌شده: {data.maximum_recorded_event_count}؛ "
            f"تعداد تلاش‌های هم‌رتبه: {data.tied_attempt_count}."
        )
    return "پاسخ توضیحی گزارش در دسترس نیست."


@router.post("/telegram-templates")
def telegram_template_list(
    payload: TelegramTemplateListRequest,
    x_telegram_service_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> dict:
    """List safe template names for a linked HR identity; no question content."""
    identity = _resolve_telegram_hr(payload.telegram_user_id, db, x_telegram_service_secret)
    try:
        actor = AuthenticatedHR(
            hr_user=identity.user,
            role=HRRole(identity.role),
            session=identity.session,  # type: ignore[arg-type]
        )
        items, total = list_exam_templates(db, actor, page=1, page_size=50)
    except ExamTemplateAuthorizationError:
        raise _unauthorized() from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Template list unavailable") from None
    return {"items": [{"id": item.id, "name": item.name, "question_count": item.question_count} for item in items], "total": total}


@router.post("/telegram-chat", response_model=AssistantChatResponse)
async def telegram_assistant_chat(
    payload: TelegramAssistantChatRequest,
    x_telegram_service_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
    client: AgentServiceClient = Depends(get_agent_service_client),
) -> AssistantChatResponse:
    """Run the existing allowlisted HR reporting workflow for a linked Telegram identity."""
    identity = _resolve_telegram_hr(payload.telegram_user_id, db, x_telegram_service_secret)
    request = AssistantChatRequest(message=payload.message, exam_template_id=payload.exam_template_id)
    return await assistant_chat(request, identity, db, client)
