"""Technical Support provisioning and role-specific credential verification.

Accounts live in ``users`` and sessions are issued by the shared user-session
service. This module retains the internal provisioning operation and the
Technical Support login response contract.
"""

import secrets

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.password import hash_password, verify_password
from app.models.hr_user import HRUser
from app.schemas.staff_auth import (
    SessionTokenType,
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffLoginRequest,
    StaffSession,
    TechnicalSupportStaffIdentity,
)
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.staff_username import (
    StaffUsernameConflictError,
    reserve_staff_username,
)
from app.services.user_session import issue_session


class TechnicalUsernameConflictError(Exception):
    """The requested username already belongs to a non-Technical account."""


class TechnicalUsernameTakenError(Exception):
    """The requested username already belongs to Technical Support."""


# Fixed Argon2id hash of a random value, comparable work for unknown accounts.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def provision_technical_user(
    db: Session,
    *,
    username: str,
    password: str,
    display_name: str,
    profile_image_reference: str | None = None,
) -> HRUser:
    """Administratively create a Technical Support row in ``users``.

    The existing provisioning operation remains internal and transaction-owned
    by its caller. The reservation record preserves the current global username
    registry until its separately planned removal.
    """

    username = username.strip()
    display_name = display_name.strip()
    if not username or not display_name or not password:
        raise ValueError("username, password, and display_name are required")

    existing = db.scalar(select(HRUser).where(HRUser.username == username))
    if existing is not None:
        if existing.role == "TechnicalSupport":
            raise TechnicalUsernameTakenError("username already exists")
        raise TechnicalUsernameConflictError("username already belongs to a user")

    user = HRUser(
        username=username,
        password_hash=hash_password(password),
        first_name=display_name,
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name=display_name,
        profile_image_reference=profile_image_reference,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise TechnicalUsernameConflictError("username already exists") from exc

    try:
        reserve_staff_username(
            db,
            username=username,
            owner="TECHNICAL_SUPPORT",
            technical_user_id=user.id,
        )
    except StaffUsernameConflictError as exc:
        db.rollback()
        raise TechnicalUsernameConflictError(
            "username is already reserved by another account"
        ) from exc
    return user


def authenticate_technical(
    db: Session,
    request: StaffLoginRequest,
) -> StaffAuthenticationResponse:
    """Authenticate only a user whose persisted role is TechnicalSupport."""

    username = request.username
    password = request.password.get_secret_value()
    user = db.scalar(
        select(HRUser).where(
            HRUser.username == username, HRUser.role == "TechnicalSupport"
        )
    )
    if user is None:
        verify_password(password, _DUMMY_HASH)
        raise HRAuthenticationError()
    if not verify_password(password, user.password_hash):
        raise HRAuthenticationError()

    issued = issue_session(db, user.id)
    identity = TechnicalSupportStaffIdentity(
        identity_type=StaffIdentityType.TECHNICAL_SUPPORT,
        display_name=user.display_name or f"{user.first_name} {user.last_name}".strip(),
        profile_image_reference=user.profile_image_reference,
    )
    session = StaffSession(
        session_token=issued.raw_token,
        token_type=SessionTokenType.BEARER,
        expires_in_seconds=int(
            (issued.session.expires_at - issued.session.issued_at).total_seconds()
        ),
        issued_at=issued.session.issued_at,
    )
    return StaffAuthenticationResponse(session=session, identity=identity)
