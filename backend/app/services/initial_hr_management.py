"""Provision and protect the configured initial HRManagement account."""

import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.password import hash_password
from app.models.user import User
from app.storage.question_image_service import (
    InvalidQuestionImageError,
    QuestionImageService,
    QuestionImageWriteError,
)

logger = logging.getLogger(__name__)
INITIAL_PROFILE_IMAGE_PATH = (
    Path(__file__).resolve().parents[2]
    / "assets"
    / "initial_profile"
    / "alireza.jpeg"
)


class InitialHRManagementError(RuntimeError):
    """The configured initial account cannot be safely provisioned."""


def bootstrap_initial_hr_management(
    db: Session,
    *,
    username: str,
    password: str,
    profile_image_service: QuestionImageService,
) -> User:
    """Create the initial system account once, without taking over other users."""

    normalized_username = username.strip()
    if not normalized_username or not password.strip():
        raise InitialHRManagementError(
            "Initial HRManagement username and password must not be blank"
        )

    system_account = db.scalar(
        select(User).where(User.is_system_account.is_(True)).with_for_update()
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
        _attach_profile_image_if_missing(system_account, profile_image_service)
        return system_account

    username_owner = db.scalar(
        select(User).where(User.username == normalized_username)
    )
    if username_owner is not None:
        raise InitialHRManagementError(
            "The configured initial username belongs to a non-system account"
        )

    account = User(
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
            select(User).where(User.is_system_account.is_(True))
        )
        if (
            concurrent_system_account is not None
            and concurrent_system_account.username == normalized_username
            and concurrent_system_account.role == "HRManagement"
        ):
            _attach_profile_image_if_missing(
                concurrent_system_account, profile_image_service
            )
            return concurrent_system_account
        raise InitialHRManagementError(
            "The configured initial username cannot be claimed safely"
        ) from None

    _attach_profile_image_if_missing(account, profile_image_service)
    return account


def _attach_profile_image_if_missing(
    account: User,
    image_service: QuestionImageService,
) -> None:
    """Attach the packaged default image only when the account has no reference."""

    if account.profile_image_reference and account.profile_image_reference.strip():
        return

    try:
        with INITIAL_PROFILE_IMAGE_PATH.open("rb") as source:
            stored = image_service.store(source)
    except FileNotFoundError:
        logger.error(
            "Initial HRManagement profile image is missing; the account will be "
            "kept without a profile image."
        )
        return
    except InvalidQuestionImageError:
        logger.error(
            "Initial HRManagement profile image is invalid; the account will be "
            "kept without a profile image."
        )
        return
    except (OSError, QuestionImageWriteError):
        logger.error(
            "Initial HRManagement profile image could not be stored; the account "
            "will be kept without a profile image."
        )
        return

    account.profile_image_reference = stored.identifier
