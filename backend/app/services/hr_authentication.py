"""HR username/password authentication service (Issue #82).

The service verifies locally provisioned HR accounts, resolves the authoritative
role through the Issue #249 resolver, issues a persistent opaque session, and
builds the response from the Issue #81 schemas. It never accepts a role or
identity from the client and never logs credentials or tokens.
"""

import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.password import hash_password, verify_password
from app.models.hr_user import HRUser
from app.schemas.staff_auth import (
    HRStaffIdentity,
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffLoginRequest,
    StaffRole,
    StaffSession,
    StaffUserProfile,
    SessionTokenType,
)
from app.services.hr_role_resolution import (
    HRRoleResolutionError,
    resolve_hr_role_for_user,
)
from app.services.user_session import (
    HRAuthenticationError,
    issue_session,
)


# A fixed Argon2id hash of a random value, generated at import time. It lets an
# unknown username take a comparable verification path to a wrong password
# without storing a credential or logging anything.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def authenticate_hr(
    db: Session,
    request: StaffLoginRequest,
) -> StaffAuthenticationResponse:
    """Authenticate an HR login and return the strict staff response."""

    username = request.username
    password = request.password.get_secret_value()

    hr_user = db.scalar(select(HRUser).where(HRUser.username == username))

    if hr_user is None:
        # Comparable work for unknown accounts; never reveal account existence.
        verify_password(password, _DUMMY_HASH)
        raise HRAuthenticationError()

    if not verify_password(password, hr_user.password_hash):
        raise HRAuthenticationError()

    try:
        role = resolve_hr_role_for_user(db, hr_user)
    except (HRRoleResolutionError, LookupError, ValueError):
        # Fail closed: no valid persisted role means no authenticated session.
        # SQLAlchemy raises LookupError while loading a corrupt Enum value,
        # before the resolver can translate it, so that is caught here too.
        raise HRAuthenticationError() from None

    issued = issue_session(db, hr_user.id)

    display_name = f"{hr_user.first_name} {hr_user.last_name}".strip()
    identity = HRStaffIdentity(
        identity_type=StaffIdentityType.HR,
        hr_role=role,
        display_name=display_name,
        profile_image_reference=hr_user.profile_image_reference,
    )
    session = StaffSession(
        session_token=issued.raw_token,
        token_type=SessionTokenType.BEARER,
        expires_in_seconds=int(
            (issued.session.expires_at - issued.session.issued_at).total_seconds()
        ),
        issued_at=issued.session.issued_at,
    )
    profile = StaffUserProfile(
        id=hr_user.id,
        username=hr_user.username,
        first_name=hr_user.first_name,
        last_name=hr_user.last_name,
        display_name=hr_user.display_name,
        position=hr_user.position,
        role=StaffRole(role.value),
        profile_image_reference=hr_user.profile_image_reference,
    )
    return StaffAuthenticationResponse(
        session=session, user=profile, identity=identity
    )
