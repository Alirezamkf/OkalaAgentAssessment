"""Telegram-only HR workflow for creating candidate-specific exam invitations.

The Backend remains the authority for HR identity, template access, validation,
exam lifecycle, candidate matching, question snapshots, and invitation tokens.
No database schema changes or additional persistence are introduced.
"""
from __future__ import annotations

import hmac
import os
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, EmailStr, Field, StrictInt, StrictStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.models.exam_template_question import ExamTemplateQuestion
from app.models.user import User
from app.schemas.candidate import CandidateInvitationRequest
from app.schemas.exam import ExamCreateRequest
from app.services.candidate_registration import (
    CandidateIdentityConflictError,
    ExamNotFoundError,
    InvalidQuestionSelectionError,
    register_candidate_for_exam,
)
from app.services.exam_creation import ExamTemplateNotFoundError as ExamCreationTemplateNotFoundError, create_exam
from app.services.exam_name import ExamNameConflictError
from app.services.exam_publication import (
    ExamPublishIneligibleStateError,
    ExamPublishNotFoundError,
    ExamPublishValidationFailedError,
    publish_exam,
)
from app.services.exam_template_listing import get_exam_template, list_exam_templates
from app.services.exam_template_question_creation import (\n    ExamTemplateAuthorizationError,\n    ExamTemplateNotFoundError as TemplateNotFoundError,\n)
from app.services.invitation_token import InvitationTokenUnavailableError
from app.services.telegram_linking import (
    create_redis_client,
    resolve_telegram_user,
    unlink_user,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/telegram/assessment", tags=["Telegram assessment"])
_ALLOWED_ROLES = {HRRole.HR.value, HRRole.HR_ADMIN.value, HRRole.HR_MANAGEMENT.value}
EXAM_DURATION_MINUTES = 25
INVITATION_WINDOW = timedelta(hours=24)


class TelegramIdentityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    telegram_user_id: StrictInt = Field(gt=0)


class TelegramCandidateInvitationRequest(TelegramIdentityRequest):
    first_name: StrictStr = Field(min_length=1, max_length=100)
    last_name: StrictStr = Field(min_length=1, max_length=100)
    exam_template_id: StrictInt = Field(gt=0)
    email: EmailStr | None = None
    phone: StrictStr | None = Field(default=None, max_length=50)
    phone_region: StrictStr | None = Field(default=None, min_length=2, max_length=2)


class TelegramTemplateItem(BaseModel):
    id: int
    name: str
    question_count: int


class TelegramTemplateListResponse(BaseModel):
    items: list[TelegramTemplateItem]
    total: int


class TelegramCandidateInvitationResponse(BaseModel):
    exam_id: int
    invitation_id: int
    candidate_name: str
    template_name: str
    invitation_url: str
    duration_minutes: int
    available_until: datetime


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _resolve_hr(telegram_user_id: int, db: Session, service_secret: str | None) -> AuthenticatedHR:
    expected = os.getenv("TELEGRAM_BOT_SHARED_SECRET", "").strip()
    if not expected or not service_secret or not hmac.compare_digest(expected, service_secret):
        raise _unauthorized()

    redis_url = os.getenv("REDIS_URL", "").strip()
    if not redis_url:
        raise HTTPException(status_code=503, detail="Telegram assessment unavailable")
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

    return AuthenticatedHR(hr_user=user, role=HRRole(role), session=None)  # type: ignore[arg-type]


def _frontend_invitation_url(token: str) -> str:
    base = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if not base.startswith(("http://", "https://")):
        raise HTTPException(status_code=503, detail="Candidate invitation links are not configured")
    return f"{base}/exam/inv/{quote(token, safe='')}"


@router.post("/templates", response_model=TelegramTemplateListResponse)
def telegram_assessment_templates(
    payload: TelegramIdentityRequest,
    x_telegram_service_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> TelegramTemplateListResponse:
    """Return only template names and counts to a linked, authorized HR account."""
    actor = _resolve_hr(payload.telegram_user_id, db, x_telegram_service_secret)
    try:
        items, total = list_exam_templates(db, actor, page=1, page_size=50)
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="Template list unavailable") from None
    return TelegramTemplateListResponse(
        items=[
            TelegramTemplateItem(id=item.id, name=item.name, question_count=item.question_count)
            for item in items
        ],
        total=total,
    )


@router.post("/invitations", response_model=TelegramCandidateInvitationResponse,
             status_code=status.HTTP_201_CREATED)
def create_telegram_candidate_invitation(
    payload: TelegramCandidateInvitationRequest,
    x_telegram_service_secret: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> TelegramCandidateInvitationResponse:
    """Atomically create, invite, snapshot, and publish one candidate-specific exam."""
    actor = _resolve_hr(payload.telegram_user_id, db, x_telegram_service_secret)
    # Validate link configuration before creating any rows.
    frontend_url = os.getenv("FRONTEND_URL", "").strip().rstrip("/")
    if not frontend_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=503, detail="Candidate invitation links are not configured")

    try:
        templates, _ = list_exam_templates(db, actor, page=1, page_size=100)
        template = next((item for item in templates if item.id == payload.exam_template_id), None)
        if template is None:
            raise HTTPException(status_code=404, detail="Exam template not found")

        question_ids = list(db.scalars(
            select(ExamTemplateQuestion.id)
            .where(ExamTemplateQuestion.exam_template_id == payload.exam_template_id)
            .order_by(ExamTemplateQuestion.position, ExamTemplateQuestion.id)
        ).all())
        if not question_ids:
            raise HTTPException(status_code=422, detail="Selected template has no questions")

        now = datetime.now(timezone.utc)
        available_until = now + INVITATION_WINDOW
        candidate_name = f"{payload.first_name.strip()} {payload.last_name.strip()}".strip()
        exam = create_exam(
            db,
            request=ExamCreateRequest(
                name=f"{candidate_name} - {template.name}",
                exam_template_id=payload.exam_template_id,
                duration_minutes=EXAM_DURATION_MINUTES,
                available_from=now,
                available_until=available_until,
            ),
            created_by_hr_user_id=actor.hr_user.id,
        )
        invitation = register_candidate_for_exam(
            db,
            CandidateInvitationRequest(
                exam_id=exam.id,
                first_name=payload.first_name,
                last_name=payload.last_name,
                email=payload.email,
                phone=payload.phone,
                phone_region=payload.phone_region,
                exam_template_question_ids=question_ids,
            ),
            expires_at=available_until,
        )
        publish_exam(db, exam_id=exam.id)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except (ExamCreationTemplateNotFoundError, TemplateNotFoundError, ExamPublishNotFoundError):
        db.rollback()
        raise HTTPException(status_code=404, detail="Exam template not found") from None
    except (ExamNameConflictError, CandidateIdentityConflictError, ExamPublishIneligibleStateError):
        db.rollback()
        raise HTTPException(status_code=409, detail="Candidate assessment could not be created") from None
    except (InvalidQuestionSelectionError, ExamPublishValidationFailedError, ValueError):
        db.rollback()
        raise HTTPException(status_code=422, detail="Selected template is not ready for an assessment") from None
    except (ExamNotFoundError, InvitationTokenUnavailableError):
        db.rollback()
        raise HTTPException(status_code=503, detail="Candidate invitation could not be created") from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=500, detail="Candidate assessment could not be created") from None
    except Exception:
        db.rollback()
        raise

    # The raw bearer token is used only to compose the URL and is never logged,
    # persisted in bot state, or returned as a separate field.
    return TelegramCandidateInvitationResponse(
        exam_id=exam.id,
        invitation_id=invitation.invitation_id,
        candidate_name=invitation.candidate_name,
        template_name=template.name,
        invitation_url=f"{frontend_url}/exam/inv/{quote(invitation.invitation_token, safe='')}",
        duration_minutes=EXAM_DURATION_MINUTES,
        available_until=available_until,
    )
