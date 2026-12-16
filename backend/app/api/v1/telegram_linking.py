"""Telegram pairing endpoints. Bot access uses a dedicated service secret."""
from __future__ import annotations

import hmac
import logging
import os
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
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
    challenge_key,
    inspect_pairing_code,
    redis_endpoint_fingerprint,
    link_telegram_user,
    resolve_telegram_user,
    unlink_user,
)

router = APIRouter(prefix="/api/v1/telegram", tags=["telegram-linking"])
logger = logging.getLogger(__name__)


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
    request: Request,
    response: Response,
    _: None = Depends(_require_bot_secret),
) -> PairingChallengeResponse:
    client = _redis()
    correlation_id = request.headers.get("X-Correlation-ID") or request.state.correlation_id
    response.headers["X-Correlation-ID"] = correlation_id
    logger.info("telegram_challenge_received correlation_id=%s redis_fingerprint=%s", correlation_id, redis_endpoint_fingerprint(os.getenv("REDIS_URL", "")))
    try:
        code = issue_pairing_code(client, payload.telegram_user_id)
        ttl = int(client.ttl(challenge_key(code)))
        logger.info("telegram_challenge_stored correlation_id=%s result=stored ttl_seconds=%s", correlation_id, ttl)
        return PairingChallengeResponse(code=code)
    except RedisError:
        logger.warning("telegram_challenge_stored correlation_id=%s result=redis_error", correlation_id)
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    except RuntimeError:
        logger.warning("telegram_challenge_stored correlation_id=%s result=allocation_failed", correlation_id)
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.post("/confirm", status_code=status.HTTP_200_OK)
def confirm_pairing(
    payload: PairingConfirmRequest,
    request: Request,
    response: Response,
    authenticated=Depends(get_authenticated_hr),
) -> None:
    client = _redis()
    correlation_id = request.headers.get("X-Correlation-ID") or request.state.correlation_id
    response.headers["X-Correlation-ID"] = correlation_id
    logger.info("telegram_confirm_received correlation_id=%s redis_fingerprint=%s", correlation_id, redis_endpoint_fingerprint(os.getenv("REDIS_URL", "")))
    try:
        before_exists, before_ttl = inspect_pairing_code(client, payload.code)
        telegram_user_id = consume_pairing_code(client, payload.code)
        outcome = "present" if before_exists and telegram_user_id is not None else "missing"
        logger.info("telegram_confirm_consumed correlation_id=%s result=%s ttl_before_seconds=%s", correlation_id, outcome, before_ttl)
        if telegram_user_id is None:
            raise HTTPException(status_code=400, detail="Invalid or expired pairing code")
        link_telegram_user(client, telegram_user_id, authenticated.hr_user.id)
        logger.info("telegram_confirm_response correlation_id=%s http_status=200", correlation_id)
    except RedisError:
        logger.warning("telegram_confirm_consumed correlation_id=%s result=redis_error", correlation_id)
        logger.info("telegram_confirm_response correlation_id=%s http_status=503", correlation_id)
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    except HTTPException as error:
        logger.info("telegram_confirm_response correlation_id=%s http_status=%s", correlation_id, error.status_code)
        raise
    finally:
        client.close()


@router.post("/diagnostic/challenge")
def diagnose_challenge(
    payload: PairingConfirmRequest,
    request: Request,
    response: Response,
    authenticated=Depends(get_authenticated_hr),
) -> dict[str, int | bool | str]:
    """Check challenge presence and TTL without reading or consuming its value."""
    client = _redis()
    correlation_id = request.headers.get("X-Correlation-ID") or request.state.correlation_id
    response.headers["X-Correlation-ID"] = correlation_id
    try:
        exists, ttl = inspect_pairing_code(client, payload.code)
        logger.info("telegram_challenge_diagnostic correlation_id=%s result=%s ttl_seconds=%s", correlation_id, "present" if exists else "missing", ttl)
        return {"exists": exists, "ttl_seconds": ttl, "correlation_id": correlation_id}
    except RedisError:
        logger.warning("telegram_challenge_diagnostic correlation_id=%s result=redis_error", correlation_id)
        raise HTTPException(status_code=503, detail="Telegram linking unavailable") from None
    finally:
        client.close()


@router.post("/diagnostic/confirm")
def diagnose_confirm(
    payload: PairingConfirmRequest,
    request: Request,
    response: Response,
    authenticated=Depends(get_authenticated_hr),
) -> dict[str, int | bool | str]:
    """Alias for the same non-consuming probe, convenient alongside confirm."""
    return diagnose_challenge(payload, request, response, authenticated)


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


@router.delete("/link", status_code=status.HTTP_200_OK)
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
