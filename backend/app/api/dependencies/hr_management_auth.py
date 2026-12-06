"""Authenticated HR management dependencies (Issue #245).

These wrap the Issue #82 authentication dependency and enforce the approved role
matrix on the server. Technical Support can never satisfy them: only an HR
session resolves to ``AuthenticatedHR`` in the first place.
"""

from fastapi import Depends, HTTPException, status

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.services.hr_account_management import HRAuthorizationError, require_hr_management_access
from app.services.user_session import AuthenticatedHR


def get_hr_management_actor(
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
) -> AuthenticatedHR:
    """Return an authenticated actor allowed to access HR management."""

    try:
        require_hr_management_access(actor)
    except HRAuthorizationError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from None
    return actor
