"""Shared staff login orchestration for HR and Technical Support (Issue #83).

This service reads the single account selected by a globally unique username
and delegates credential verification and session issuance to the shared
services. It never verifies a password itself, never accepts an identity or
role from the client, and never logs credentials or tokens.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.hr_user import HRUser
from app.schemas.staff_auth import (
    StaffAuthenticationResponse,
    StaffLoginRequest,
)
from app.services.hr_authentication import authenticate_hr
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.technical_authentication import authenticate_technical


def _unauthorized() -> HRAuthenticationError:
    """Return the same generic failure used by both authentication services."""

    return HRAuthenticationError()


def authenticate_staff(
    db: Session,
    request: StaffLoginRequest,
) -> StaffAuthenticationResponse:
    """Authenticate one shared staff login and return the strict #81 response.

    Unknown usernames, wrong passwords, missing roles, and unsupported roles
    all raise the same generic ``HRAuthenticationError``. On any failure no
    new session is left behind.
    """

    username = request.username
    user = db.scalar(select(HRUser).where(HRUser.username == username))

    try:
        if user is not None and user.role == "TechnicalSupport":
            return authenticate_technical(db, request)
        # HR roles and unsupported/missing users use the HR verifier. The HR
        # role resolver rejects NULL, candidate, and every unsupported value.
        return authenticate_hr(db, request)
    except HRAuthenticationError:
        raise _unauthorized() from None
