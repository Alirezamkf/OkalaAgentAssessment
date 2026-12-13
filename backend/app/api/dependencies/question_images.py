"""Shared question-image service and its authoring authorization dependency.

The service is the Issue #196 implementation, reused unchanged. Nothing in this
module stores, validates, or reads image bytes itself: it only decides which
private directory backs the existing service and which authenticated identities
may act on question images.

Why a second storage directory
------------------------------
Question images are not profile images. ``profile_images.py`` points the same
service at ``/var/lib/okala/profile-images`` and caps uploads at 5 MB, because a
profile picture is a small avatar. A question image is exam content, so it gets
its own directory and the project's own configured limit
(``QUESTION_IMAGE_MAX_BYTES`` / ``QUESTION_IMAGE_MAX_PIXELS``) rather than the
profile cap. Reusing the profile directory would mix two unrelated retention and
access domains in one folder, and reusing its 5 MB cap would invent a question
limit the project never set.

The identifier namespace is shared in one respect only: both directories are
private and both store under the service-generated opaque identifier. They are
separate directories, so an identifier from one cannot resolve in the other.
"""

import os
from functools import lru_cache
from pathlib import Path

from fastapi import Depends, HTTPException, status

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.core.config import load_question_image_limits
from app.services.exam_template_question_creation import (
    ExamTemplateAuthorizationError,
    require_template_management_access,
)
from app.services.user_session import AuthenticatedHR
from app.storage.filesystem_question_image_storage import (
    FileSystemQuestionImageStorage,
)
from app.storage.question_image_service import (
    QuestionImageLimits,
    QuestionImageService,
)

QUESTION_IMAGE_STORAGE_DIRECTORY_ENV = "QUESTION_IMAGE_STORAGE_DIRECTORY"
DEFAULT_QUESTION_IMAGE_STORAGE_DIRECTORY = "/var/lib/okala/question-images"


@lru_cache(maxsize=1)
def get_question_image_service() -> QuestionImageService:
    """Return the one question-image service for this process.

    The size and pixel limits come from ``load_question_image_limits()``, which
    reads ``QUESTION_IMAGE_MAX_BYTES`` and ``QUESTION_IMAGE_MAX_PIXELS`` and
    falls back to the project defaults. No limit is defined here: the service
    already owns that decision, and a second definition could disagree with it.
    """

    directory = os.environ.get(
        QUESTION_IMAGE_STORAGE_DIRECTORY_ENV,
        DEFAULT_QUESTION_IMAGE_STORAGE_DIRECTORY,
    )
    max_bytes, max_pixels = load_question_image_limits()
    return QuestionImageService(
        FileSystemQuestionImageStorage(Path(directory)),
        limits=QuestionImageLimits(max_bytes=max_bytes, max_pixels=max_pixels),
    )


def get_question_image_author(
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
) -> AuthenticatedHR:
    """Return an authenticated HR identity that may manage question images.

    ``get_authenticated_hr`` already admits exactly the three persisted HR roles
    and refuses a Technical Support session at authentication, so this dependency
    adds no role of its own. It calls the same
    ``require_template_management_access`` function the template and question
    services call, so question images follow one authorization rule rather than
    a parallel one that could drift. If the product ever narrows template
    authoring to a subset of roles, image authoring narrows with it.

    The failure is a fixed 403. It names neither the role held nor the permission
    missing, matching the template routes.
    """

    try:
        require_template_management_access(actor)
    except ExamTemplateAuthorizationError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden"
        ) from None
    return actor
