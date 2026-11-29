"""Issue, validate, and revoke opaque HR login sessions (Issue #82).

The raw token is returned only to the caller that issues it. The database holds
only its SHA-256 digest. Validation fails closed for every unusable session and
never trusts identity or role data supplied by the client.
"""

import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import (
    load_hr_session_lifetime_seconds,
)
from app.core.security import token_digest
from app.models.hr_session import HRSession
from app.models.hr_user import HRUser
from app.domain.hr_roles import HRRole
from app.services.hr_role_resolution import (
    HRRoleResolutionError,
    resolve_hr_role_for_user,
)


TOKEN_ENTROPY_BYTES = 32
MAX_TOKEN_LENGTH = 512
# secrets.token_urlsafe emits only these characters, without padding.
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


class HRAuthenticationError(Exception):
    """Generic authentication failure with a fixed, non-revealing message."""

    def __init__(self) -> None:
        super().__init__("Invalid authentication credentials")


@dataclass(frozen=True)
class IssuedSession:
    """Raw token for the response plus the persisted session record."""

    raw_token: str
    session: HRSession


@dataclass(frozen=True)
class AuthenticatedHR:
    """Trusted identity resolved entirely from server-side state."""

    hr_user: HRUser
    role: HRRole
    session: HRSession


def _utc_now() -> datetime:
    """Return the current UTC time as a timezone-aware datetime."""

    return datetime.now(timezone.utc)


def generate_session_token() -> str:
    """Return a fresh opaque bearer token with 256 bits of entropy."""

    return secrets.token_urlsafe(TOKEN_ENTROPY_BYTES)


def is_well_formed_token(token: object) -> bool:
    """Reject missing, non-string, oversized, or non-URL-safe tokens."""

    if not isinstance(token, str):
        return False
    if not 1 <= len(token) <= MAX_TOKEN_LENGTH:
        return False
    return _TOKEN_PATTERN.fullmatch(token) is not None


def issue_session(
    db: Session,
    hr_user_id: int,
    *,
    lifetime_seconds: int | None = None,
) -> IssuedSession:
    """Persist a new session and return its raw token once.

    The caller owns the transaction: this function flushes but does not commit,
    so session issuance can be atomic with the rest of the login operation.
    """

    lifetime = (
        load_hr_session_lifetime_seconds()
        if lifetime_seconds is None
        else lifetime_seconds
    )
    if not isinstance(lifetime, int) or isinstance(lifetime, bool) or lifetime <= 0:
        raise ValueError("session lifetime must be a positive integer")

    raw_token = generate_session_token()
    issued_at = _utc_now()
    session = HRSession(
        token_digest=token_digest(raw_token),
        hr_user_id=hr_user_id,
        issued_at=issued_at,
        expires_at=issued_at + timedelta(seconds=lifetime),
        revoked_at=None,
    )
    db.add(session)
    db.flush()
    return IssuedSession(raw_token=raw_token, session=session)


def validate_session(db: Session, token: object) -> AuthenticatedHR:
    """Resolve a bearer token to a trusted HR identity, or fail closed."""

    if not is_well_formed_token(token):
        raise HRAuthenticationError()

    digest = token_digest(token)
    session = db.scalar(select(HRSession).where(HRSession.token_digest == digest))
    if session is None or not hmac.compare_digest(session.token_digest, digest):
        raise HRAuthenticationError()

    now = _utc_now()
    if session.revoked_at is not None:
        raise HRAuthenticationError()
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    if expires_at <= now:
        raise HRAuthenticationError()

    hr_user = db.get(HRUser, session.hr_user_id)
    if hr_user is None:
        raise HRAuthenticationError()

    try:
        role = resolve_hr_role_for_user(db, hr_user)
    except (HRRoleResolutionError, LookupError, ValueError):
        # A missing or unsupported persisted role must never become access.
        # SQLAlchemy raises LookupError while loading a corrupt Enum value,
        # before the resolver can translate it, so that is caught here too.
        raise HRAuthenticationError() from None

    return AuthenticatedHR(hr_user=hr_user, role=role, session=session)


def revoke_session(db: Session, token: object) -> None:
    """Mark a known session revoked. No-op for unknown or malformed tokens."""

    if not is_well_formed_token(token):
        return
    digest = token_digest(token)
    session = db.scalar(select(HRSession).where(HRSession.token_digest == digest))
    if session is None or not hmac.compare_digest(session.token_digest, digest):
        return
    if session.revoked_at is None:
        session.revoked_at = _utc_now()
        db.flush()
