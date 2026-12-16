"""Shared profile-image service configured with the backend's private storage."""

import os
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import load_question_image_limits
from app.database.connection import get_db
from app.services.user_session import (
    AuthenticatedUser,
    HRAuthenticationError,
    validate_user_session,
)
from app.storage.filesystem_question_image_storage import (
    FileSystemQuestionImageStorage,
)
from app.storage.question_image_service import (
    QuestionImageLimits,
    QuestionImageService,
)

PROFILE_IMAGE_STORAGE_DIRECTORY_ENV = "PROFILE_IMAGE_STORAGE_DIRECTORY"
DEFAULT_PROFILE_IMAGE_STORAGE_DIRECTORY = "/var/lib/okala/profile-images"
MAX_PROFILE_IMAGE_BYTES = 5 * 1024 * 1024


@lru_cache(maxsize=1)
def get_profile_image_service() -> QuestionImageService:
    directory = os.environ.get(
        PROFILE_IMAGE_STORAGE_DIRECTORY_ENV,
        DEFAULT_PROFILE_IMAGE_STORAGE_DIRECTORY,
    )
    _, max_pixels = load_question_image_limits()
    return QuestionImageService(
        FileSystemQuestionImageStorage(Path(directory)),
        limits=QuestionImageLimits(
            max_bytes=MAX_PROFILE_IMAGE_BYTES,
            max_pixels=max_pixels,
        ),
    )


def get_authenticated_profile_image_user(
    authorization: str | None = Header(default=None),
    db: Session = Depends(get_db),
) -> AuthenticatedUser:
    """Authenticate any staff role allowed to view shared staff avatars."""

    if authorization is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token or " " in token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    try:
        return validate_user_session(db, token)
    except HRAuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
