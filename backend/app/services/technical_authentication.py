"""Technical Team authentication and administrative provisioning (Issue #250).

Credentials are checked against the separate ``technical_users`` store. A
username that also exists in ``users`` is a collision: it is resolved
deterministically in favour of the HR account and never silently authenticates
a Technical Team account. Login never accepts an identity or role from the
client, and no public registration path exists.
"""

import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.password import hash_password, verify_password
from app.models.hr_user import HRUser
from app.models.technical_user import TechnicalUser
from app.schemas.staff_auth import (
    SessionTokenType,
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffSession,
    StaffLoginRequest,
    TechnicalSupportStaffIdentity,
)
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.staff_username import (
    StaffUsernameConflictError,
    reserve_staff_username,
)
from app.services.technical_session import issue_session


class TechnicalUsernameConflictError(Exception):
    """The requested username already belongs to an HR account."""


class TechnicalUsernameTakenError(Exception):
    """The requested username already belongs to a Technical Team account."""


# Fixed Argon2id hash of a random value, comparable work for unknown accounts.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(32))


def _username_collides_with_hr(db: Session, username: str) -> bool:
    return (
        db.scalar(select(HRUser.id).where(HRUser.username == username)) is not None
    )


def provision_technical_user(
    db: Session,
    *,
    username: str,
    password: str,
    display_name: str,
    profile_image_reference: str | None = None,
) -> TechnicalUser:
    """Administratively create a Technical Team account (no public endpoint).

    This is an internal backend function for an approved provisioning procedure;
    it is not exposed as an API route. It stores only an Argon2id hash and
    claims the username in the shared reservation table in the same transaction,
    so identities can never be confused even under concurrent provisioning. The
    caller owns the transaction (flush, no commit).
    """

    username = username.strip()
    display_name = display_name.strip()
    if not username or not display_name or not password:
        raise ValueError("username, password, and display_name are required")

    if _username_collides_with_hr(db, username):
        raise TechnicalUsernameConflictError(
            "username is reserved by an HR account"
        )
    existing = db.scalar(
        select(TechnicalUser.id).where(TechnicalUser.username == username)
    )
    if existing is not None:
        raise TechnicalUsernameTakenError("username already exists")

    user = TechnicalUser(
        username=username,
        password_hash=hash_password(password),
        display_name=display_name,
        profile_image_reference=profile_image_reference,
    )
    db.add(user)
    try:
        db.flush()
    except Exception:
        db.rollback()
        raise

    try:
        reserve_staff_username(
            db, username=username, owner="TECHNICAL_SUPPORT", technical_user_id=user.id
        )
    except StaffUsernameConflictError as exc:
        # The reservation is the cross-store authority. Roll back the account
        # so a failed claim never leaves an unreserved Technical account.
        db.rollback()
        raise TechnicalUsernameConflictError(
            "username is reserved by an HR account"
        ) from exc
    return user


def authenticate_technical(
    db: Session,
    request: StaffLoginRequest,
) -> StaffAuthenticationResponse:
    """Authenticate a Technical Team login and return the strict #81 response.

    Unknown usernames and wrong passwords raise the same generic error. A
    username that belongs to an HR account is treated as an unknown Technical
    account: it never authenticates as Technical Team. ``login_context`` is a
    routing hint only and is never used to select an identity or grant access.
    """

    username = request.username
    password = request.password.get_secret_value()

    user = db.scalar(select(TechnicalUser).where(TechnicalUser.username == username))

    if user is None or _username_collides_with_hr(db, username):
        # Comparable work for unknown/collision accounts; never reveal existence.
        verify_password(password, _DUMMY_HASH)
        raise HRAuthenticationError()

    if not verify_password(password, user.password_hash):
        raise HRAuthenticationError()

    issued = issue_session(db, user.id)
    identity = TechnicalSupportStaffIdentity(
        identity_type=StaffIdentityType.TECHNICAL_SUPPORT,
        display_name=user.display_name,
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
