"""Provision and protect the configured initial HRManagement account."""

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.password import hash_password
from app.models.hr_user import HRUser


class InitialHRManagementError(RuntimeError):
    """The configured initial account cannot be safely provisioned."""


def bootstrap_initial_hr_management(
    db: Session,
    *,
    username: str,
    password: str,
) -> HRUser:
    """Create the initial system account once, without taking over other users."""

    normalized_username = username.strip()
    if not normalized_username or not password.strip():
        raise InitialHRManagementError(
            "Initial HRManagement username and password must not be blank"
        )

    system_account = db.scalar(
        select(HRUser).where(HRUser.is_system_account.is_(True))
    )
    if system_account is not None:
        if system_account.username != normalized_username:
            raise InitialHRManagementError(
                "The configured username does not match the existing system account"
            )
        if system_account.role != "HRManagement":
            raise InitialHRManagementError(
                "The existing system account does not have the HRManagement role"
            )
        return system_account

    username_owner = db.scalar(
        select(HRUser).where(HRUser.username == normalized_username)
    )
    if username_owner is not None:
        raise InitialHRManagementError(
            "The configured initial username belongs to a non-system account"
        )

    account = HRUser(
        username=normalized_username,
        password_hash=hash_password(password),
        first_name="علیرضا",
        last_name="فراهانی",
        position="مدیر سیستم",
        role="HRManagement",
        is_system_account=True,
    )
    try:
        with db.begin_nested():
            db.add(account)
            db.flush()
    except IntegrityError:
        concurrent_system_account = db.scalar(
            select(HRUser).where(HRUser.is_system_account.is_(True))
        )
        if (
            concurrent_system_account is not None
            and concurrent_system_account.username == normalized_username
            and concurrent_system_account.role == "HRManagement"
        ):
            return concurrent_system_account
        raise InitialHRManagementError(
            "The configured initial username cannot be claimed safely"
        ) from None

    return account
