"""Issue, validate, and revoke Technical Team sessions (Issue #250).

This mirrors the Issue #82 session mechanism without sharing its table: opaque
tokens, SHA-256 digests only, constant-time digest comparison, and fail-closed
validation. A token issued here resolves only to a Technical Team identity.
"""

import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import load_hr_session_lifetime_seconds
from app.core.security import token_digest
from app.domain.technical_identity import StaffIdentityKind
from app.models.technical_session import TechnicalSession
from app.models.technical_user import TechnicalUser


TOKEN_ENTROPY_BYTES = 32
MAX_TOKEN_LENGTH = 512
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class TechnicalAuthenticationError(Exception):
    """Generic authentication failure with a fixed, non-revealing message."""

    def __init__(self) -> None:
        super().__init__("Invalid authentication credentials")


@dataclass(frozen=True)
class IssuedTechnicalSession:
    """Raw token for the response plus the persisted session record."""

    raw_token: str
    session: TechnicalSession


@dataclass(frozen=True)
class AuthenticatedTechnical:
    """Trusted Technical Team identity resolved from server-side state."""

    technical_user: TechnicalUser
    identity_kind: StaffIdentityKind
    session: TechnicalSession


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def generate_session_token() -> str:
    """Return a fresh opaque bearer token with 256 bits of entropy."""

    return secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)


def is_well_formed_token(token: object) -> bool:
    if not isinstance(token, str):
        return False
    if not 1 <= len(token) <= MAX_TOKEN_LENGTH:
        return False
    return _TOKEN_PATTERN.fullmatch(token) is not None


def issue_session(
    db: Session,
    technical_user_id: int,
    *,
    lifetime_seconds: int | None = None,
) -> IssuedTechnicalSession:
    """Persist a new session and return its raw token once (no commit)."""

    lifetime = (
        load_hr_session_lifetime_seconds()
        if lifetime_seconds is None
        else lifetime_seconds
    )
    if not isinstance(lifetime, int) or isinstance(lifetime, bool) or lifetime <= 0:
        raise ValueError("session lifetime must be a positive integer")

    raw_token = generate_session_token()
    issued_at = _utc_now()
    session = TechnicalSession(
        token_digest=token_digest(raw_token),
        technical_user_id=technical_user_id,
        issued_at=issued_at,
        expires_at=issued_at + timedelta(seconds=lifetime),
        revoked_at=None,
    )
    db.add(session)
    db.flush()
    return IssuedTechnicalSession(raw_token=raw_token, session=session)


def validate_session(db: Session, token: object) -> AuthenticatedTechnical:
    """Resolve a bearer token to a trusted Technical identity, or fail closed."""

    if not is_well_formed_token(token):
        raise TechnicalAuthenticationError()

    digest = token_digest(token)
    session = db.scalar(
        select(TechnicalSession).where(TechnicalSession.token_digest == digest)
    )
    if session is None or not hmac.compare_digest(session.token_digest, digest):
        raise TechnicalAuthenticationError()

    now = _utc_now()
    if session.revoked_at is not None:
        raise TechnicalAuthenticationError()
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        raise TechnicalAuthenticationError()

    user = db.get(TechnicalUser, session.technical_user_id)
    if user is None:
        raise TechnicalAuthenticationError()

    return AuthenticatedTechnical(
        technical_user=user,
        identity_kind=StaffIdentityKind.TECHNICAL_TEAM,
        session=session,
    )


def revoke_session(db: Session, token: object) -> None:
    """Mark a known session revoked. No-op for unknown or malformed tokens."""

    if not is_well_formed_token(token):
        return
    digest = token_digest(token)
    session = db.scalar(
        select(TechnicalSession).where(TechnicalSession.token_digest == digest)
    )
    if session is None or not hmac.compare_digest(session.token_digest, digest):
        return
    if session.revoked_at is None:
        session.revoked_at = _utc_now()
        db.flush()
