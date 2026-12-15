"""Authenticated Technical Team dependency (Issue #250).

Protected operational routes depend on ``get_authenticated_technical`` to get a
trusted identity resolved from a server-side session. The identity kind is
checked explicitly, so an HR session can never satisfy this dependency and a
Technical session can never be interpreted as HR.
"""

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.services.operational_events import record_operational_event
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.user_session import AuthenticatedUser, validate_user_session


def _record_technical_auth_failure(category: str, reason: str) -> None:
    """Record one operational event for a refused Technical Team request.

    Only a fixed reason code is recorded. The Authorization header, the bearer
    token, the account name, and the session identifier are never passed here.
    """

    record_operational_event(
        category=category,  # type: ignore[arg-type]
        severity="warning",
        service="backend",
        message=f"Technical route access refused: {reason}",
        http_status=status.HTTP_401_UNAUTHORIZED,
        error_type=reason,
    )


def _unauthorized() -> HTTPException:
    """Return a fresh 401 for each failure (no shared mutable exception)."""

    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_authenticated_technical(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    """Resolve a bearer session to a trusted Technical Team identity."""

    if authorization is None:
        _record_technical_auth_failure("authentication_failure", "missing_credentials")
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        _record_technical_auth_failure("authentication_failure", "malformed_credentials")
        raise _unauthorized()
    try:
        identity = validate_user_session(db, token)
    except HRAuthenticationError:
        _record_technical_auth_failure("authentication_failure", "invalid_session")
        raise _unauthorized() from None
    if identity.role != "TechnicalSupport":
        _record_technical_auth_failure("authorization_failure", "role_not_permitted")
        raise _unauthorized()
    return identity
