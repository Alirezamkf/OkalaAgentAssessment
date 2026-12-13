"""Shared profile-image service configured with the backend's private storage."""

import os
from functools import lru_cache
from pathlib import Path

from app.storage.filesystem_question_image_storage import (
    FileSystemQuestionImageStorage,
)
from app.storage.question_image_service import (
    QuestionImageLimits,
    QuestionImageService,
)
from app.core.config import load_question_image_limits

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
