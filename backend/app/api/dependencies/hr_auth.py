"""Reusable authenticated-HR FastAPI dependency (Issue #82).

Protected routes can depend on ``get_authenticated_hr`` to obtain a trusted
identity and authoritative role resolved from persisted server-side state.
This module performs authentication only; permission enforcement belongs to
the authorization layer (Issue #245).
"""

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.services.user_session import (
    AuthenticatedHR,
    HRAuthenticationError,
    validate_session,
)


def _unauthorized() -> HTTPException:
    """Return a fresh 401 for each failure.

    Raising a shared exception instance would attach a traceback to a module-level
    object and retain request state across requests, so every failure builds its
    own exception.
    """

    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid authentication credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_authenticated_hr(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthenticatedHR:
    """Resolve a bearer session to the authenticated HR account.

    Missing, malformed, unknown, expired, revoked, or role-less credentials all
    produce the same generic 401. The raw token is never logged or echoed.
    """

    if authorization is None:
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise _unauthorized()
    try:
        return validate_session(db, token)
    except HRAuthenticationError:
        raise _unauthorized() from None
