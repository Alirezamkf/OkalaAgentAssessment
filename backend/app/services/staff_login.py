"""Shared staff login orchestration for HR and Technical Support (Issue #83).

This service resolves which local account store owns a submitted username from
trusted database state, then delegates credential verification and session
issuance to the existing Issue #82 and Issue #250 services. It never verifies a
password itself, never accepts an identity or role from the client, and never
logs credentials or tokens.

Resolution is deterministic: an HR account wins a username collision. A
Technical Support account is considered only when no HR account owns the
username, and a failed HR authentication never falls back to Technical Support.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.hr_user import HRUser
from app.schemas.staff_auth import (
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffLoginContext,
    StaffLoginRequest,
)
from app.services.hr_authentication import authenticate_hr
from app.services.hr_role_resolution import (
    HRRoleResolutionError,
    resolve_hr_role_for_user,
)
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.technical_authentication import authenticate_technical


def _unauthorized() -> HRAuthenticationError:
    """Return the same generic failure used by both authentication services."""

    return HRAuthenticationError()


def _context_allows(request: StaffLoginRequest) -> bool:
    """Report whether a context is admitted without a persisted-role check.

    ``login_context`` is a routing hint, never a grant. ``HR_PORTAL`` is
    admitted for every authenticated staff identity. ``HR_MANAGEMENT_PORTAL``
    is not admitted here: the caller enforces it after authentication by
    resolving the persisted HR role, so role data is never read for a request
    that has not authenticated.
    """

    if request.login_context is StaffLoginContext.HR_PORTAL:
        return True

    # HR_MANAGEMENT_PORTAL is restricted to HR management staff. Technical
    # Support is never admitted, and ordinary HR is not authorized for HR
    # management operations (Issue #245).
    return False


def _management_context_permitted(db: Session, hr_user: HRUser) -> bool:
    """Resolve the persisted HR role for the management portal, failing closed."""

    try:
        role = resolve_hr_role_for_user(db, hr_user)
    except (HRRoleResolutionError, LookupError, ValueError):
        return False
    return role in (HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT)


def authenticate_staff(
    db: Session,
    request: StaffLoginRequest,
) -> StaffAuthenticationResponse:
    """Authenticate one shared staff login and return the strict #81 response.

    Unknown usernames, wrong passwords, and context/identity mismatches all
    raise the same generic ``HRAuthenticationError`` with no account-source
    detail. On any failure no new session is left behind.
    """

    username = request.username

    hr_user_id = db.scalar(select(HRUser.id).where(HRUser.username == username))

    try:
        if hr_user_id is not None:
            # HR owns this username: authenticate only through #82. No fallback.
            response = authenticate_hr(db, request)
        else:
            # No HR account owns the username: delegate to #250, which itself
            # rejects any cross-store collision and uses a dummy hash for
            # unknown accounts.
            response = authenticate_technical(db, request)
    except HRAuthenticationError:
        raise _unauthorized() from None

    if not _context_allows(request):
        # The authentication service has already issued a session. Context is
        # checked only after credentials succeed so role data is never consulted
        # for an unauthenticated request. If the identity is not an authorized
        # HR management account, roll back to discard the issued session.
        hr_user = (
            db.get(HRUser, hr_user_id)
            if response.identity.identity_type is StaffIdentityType.HR
            else None
        )
        if hr_user is None or not _management_context_permitted(db, hr_user):
            db.rollback()
            raise _unauthorized()

    return response
