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

from app.core.config import load_hr_session_lifetime_seconds
from app.core.security import token_digest
from app.models.user_session import UserSession
from app.models.hr_user import HRUser
from app.domain.hr_roles import HRRole
from app.services.staff_authentication_errors import HRAuthenticationError


TOKEN_ENTROPY_BYTES = 32
MAX_TOKEN_LENGTH = 512
# secrets.token_urlsafe emits only these characters, without padding.
_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class IssuedSession:
    """Raw token for the response plus the persisted session record."""

    raw_token: str
    session: UserSession


@dataclass(frozen=True)
class AuthenticatedHR:
    """Trusted identity resolved entirely from server-side state."""

    hr_user: HRUser
    role: HRRole
    session: UserSession


@dataclass(frozen=True)
class AuthenticatedUser:
    """Trusted identity with its authoritative persisted system role."""

    user: HRUser
    role: str
    session: UserSession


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
    user_id: int,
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
    session = UserSession(
        token_digest=token_digest(raw_token),
        user_id=user_id,
        issued_at=issued_at,
        expires_at=issued_at + timedelta(seconds=lifetime),
        revoked_at=None,
    )
    db.add(session)
    db.flush()
    return IssuedSession(raw_token=raw_token, session=session)


def validate_user_session(db: Session, token: object) -> AuthenticatedUser:
    """Resolve any supported staff role from one shared user session."""

    if not is_well_formed_token(token):
        raise HRAuthenticationError()

    digest = token_digest(token)
    session = db.scalar(select(UserSession).where(UserSession.token_digest == digest))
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

    user = db.get(HRUser, session.user_id)
    if user is None:
        raise HRAuthenticationError()
    role = user.role.strip() if isinstance(user.role, str) else ""
    if role not in {member.value for member in HRRole} | {"TechnicalSupport"}:
        raise HRAuthenticationError() from None

    return AuthenticatedUser(user=user, role=role, session=session)


def validate_session(db: Session, token: object) -> AuthenticatedHR:
    """Resolve a bearer token to an HR identity, refusing other user roles."""

    authenticated = validate_user_session(db, token)
    try:
        role = HRRole(authenticated.role)
    except ValueError:
        raise HRAuthenticationError() from None
    return AuthenticatedHR(
        hr_user=authenticated.user, role=role, session=authenticated.session
    )


def revoke_session(db: Session, token: object) -> None:
    """Mark a known session revoked. No-op for unknown or malformed tokens."""

    if not is_well_formed_token(token):
        return
    digest = token_digest(token)
    session = db.scalar(select(UserSession).where(UserSession.token_digest == digest))
    if session is None or not hmac.compare_digest(session.token_digest, digest):
        return
    if session.revoked_at is None:
        session.revoked_at = _utc_now()
        db.flush()


