"""Authenticated password change for staff accounts."""

from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.password import hash_password, verify_password
from app.models.hr_user import HRUser
from app.models.user_session import UserSession
from app.services.user_session import AuthenticatedHR


class StaffPasswordChangeError(ValueError):
    """The authenticated password change request cannot be completed."""


def change_staff_password(
    db: Session,
    actor: AuthenticatedHR,
    *,
    current_password: str,
    new_password: str,
) -> None:
    """Change the authenticated user's password and revoke their other sessions."""

    user: HRUser = actor.hr_user
    if not verify_password(current_password, user.password_hash):
        raise StaffPasswordChangeError("Current password is incorrect")
    if current_password == new_password:
        raise StaffPasswordChangeError(
            "The new password must differ from the current password"
        )

    user.password_hash = hash_password(new_password)
    db.execute(
        update(UserSession)
        .where(
            UserSession.user_id == user.id,
            UserSession.id != actor.session.id,
            UserSession.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(timezone.utc))
    )
    db.flush()
