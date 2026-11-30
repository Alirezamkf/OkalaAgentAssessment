"""Authenticated Technical Team dependency (Issue #250).

Protected operational routes depend on ``get_authenticated_technical`` to get a
trusted identity resolved from a server-side session. The identity kind is
checked explicitly, so an HR session can never satisfy this dependency and a
Technical session can never be interpreted as HR.
"""

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.domain.technical_identity import StaffIdentityKind
from app.services.technical_session import (
    AuthenticatedTechnical,
    TechnicalAuthenticationError,
    validate_session,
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
) -> AuthenticatedTechnical:
    """Resolve a bearer session to a trusted Technical Team identity."""

    if authorization is None:
        raise _unauthorized()
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise _unauthorized()
    try:
        identity = validate_session(db, token)
    except TechnicalAuthenticationError:
        raise _unauthorized() from None
    if identity.identity_kind is not StaffIdentityKind.TECHNICAL_TEAM:
        raise _unauthorized()
    return identity
