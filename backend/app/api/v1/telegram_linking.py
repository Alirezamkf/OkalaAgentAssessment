"""Telegram pairing endpoints. Bot access uses a dedicated service secret."""
from __future__ import annotations

import hmac
import os
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field
from redis import Redis, RedisError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.models.user import User
from app.services.telegram_linking import (
    consume_pairing_code,
    create_redis_client,
    issue_pairing_code,
    link_telegram_user,
    resolve_telegram_user,
    unlink_user,
)

router = APIRouter(prefix="/api/v1/telegram", tags=["telegram-linking"])


class PairingChallengeRequest(BaseModel):
    telegram_user_id: int = Field(gt=0)


class PairingChallengeResponse(BaseModel):
    code: str
    expires_in_seconds: int = 300


class PairingConfirmRequest(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


class TelegramIdentityResponse(BaseModel):
    user_id: int


def _redis() -> Redis:
    url = os.getenv("REDIS_URL", "").strip()
    if not url:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable")
    return create_redis_client(url)


def _require_bot_secret(x_telegram_service_secret: Annotated[str | None, Header()] = None) -> None:
    expected = os.getenv("TELEGRAM_BOT_SHARED_SECRET", "").strip()
    if not expected or not x_telegram_service_secret or not hmac.compare_digest(
        expected, x_telegram_service_secret
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.post("/challenge", response_model=PairingChallengeResponse)
def create_challenge(
    payload: PairingChallengeRequest,
    _: None = Depends(_require_bot_secret),
) -> PairingChallengeResponse:
    client = _redis()
    try:
        code = issue_pairing_code(client, payload.telegram_user_id)
        return PairingChallengeResponse(code=code)
    except RedisError:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.post("/confirm", status_code=status.HTTP_204_NO_CONTENT)
def confirm_pairing(
    payload: PairingConfirmRequest,
    authenticated=Depends(get_authenticated_hr),
) -> None:
    client = _redis()
    try:
        telegram_user_id = consume_pairing_code(client, payload.code)
        if telegram_user_id is None:
            raise HTTPException(status_code=400, detail="Invalid or expired pairing code")
        link_telegram_user(client, telegram_user_id, authenticated.hr_user.id)
    except RedisError:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.get("/link")
def get_pairing_status(authenticated=Depends(get_authenticated_hr)) -> dict[str, bool]:
    client = _redis()
    try:
        from app.services.telegram_linking import linked_telegram_user
        return {"linked": linked_telegram_user(client, authenticated.hr_user.id) is not None}
    except RedisError:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.delete("/link", status_code=status.HTTP_204_NO_CONTENT)
def remove_pairing(authenticated=Depends(get_authenticated_hr)) -> None:
    client = _redis()
    try:
        unlink_user(client, authenticated.hr_user.id)
    except RedisError:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.post("/resolve", response_model=TelegramIdentityResponse)
def resolve_pairing(
    payload: PairingChallengeRequest,
    _: None = Depends(_require_bot_secret),
    db: Session = Depends(get_db),
) -> TelegramIdentityResponse:
    client = _redis()
    try:
        user_id = resolve_telegram_user(client, payload.telegram_user_id)
        if user_id is None:
            raise HTTPException(status_code=404, detail="Telegram account is not linked")
        user = db.get(User, user_id)
        if user is None or user.role not in {role.value for role in HRRole}:
            unlink_user(client, user_id)
            raise HTTPException(status_code=404, detail="Telegram account is not linked")
        return TelegramIdentityResponse(user_id=user_id)
    except RedisError:
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()
