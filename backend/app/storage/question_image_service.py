"""Validation and lifecycle service for optional question images.

The PRD permits PNG and JPEG only (FR-02, DD-32). It does not define a numeric
size limit or a storage provider, so the size and pixel limits here are
engineering defaults supplied by configuration, not approved product rules.

Scope: this is an independent foundation. It does not persist database
references, expose an HTTP route, decide who may view an image, or select a
production provider. A future authorized question-image API must enforce the
PRD's rule that a candidate receives the image only after that candidate's
attempt has validly entered ``In Progress`` (FR-02, FR-13, DD-32).
"""

from dataclasses import dataclass
from io import BytesIO
import secrets
from typing import BinaryIO, Mapping

from PIL import Image, UnidentifiedImageError

from app.core.config import (
    load_question_image_limits,
)
from app.storage.question_image_interface import (
    QuestionImageDeleteError,
    QuestionImageDeleteResult,
    QuestionImageReadError,
    QuestionImageStorage,
    QuestionImageStorageError,
    QuestionImageWriteError,
    StoredQuestionImage,
)

PNG_CONTENT_TYPE = "image/png"
JPEG_CONTENT_TYPE = "image/jpeg"
_ALLOWED_FORMATS = frozenset({"PNG", "JPEG"})
_CONTENT_TYPES = {"PNG": PNG_CONTENT_TYPE, "JPEG": JPEG_CONTENT_TYPE}
_READ_CHUNK_BYTES = 64 * 1024


class InvalidQuestionImageError(ValueError):
    """Upload content or size is not an allowed question image."""

    def __init__(self, reason: str) -> None:
        # Fixed, non-sensitive reasons only. Never include bytes, filenames,
        # question text, or provider details.
        super().__init__(reason)


@dataclass(frozen=True)
class QuestionImageLimits:
    """Validated limits used by one service instance."""

    max_bytes: int
    max_pixels: int


@dataclass(frozen=True)
class StoredImageReference:
    """Opaque reference returned after a successful store."""

    identifier: str

    @property
    def storage_reference(self) -> str:
        """Alias for callers that persist the reference on a question row."""

        return self.identifier


def _read_bounded(source: BinaryIO, max_bytes: int) -> bytes:
    """Read at most ``max_bytes + 1`` bytes, so oversized uploads are bounded."""

    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = source.read(min(_READ_CHUNK_BYTES, max_bytes + 1 - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            break
    return b"".join(chunks)


def _decode(content: bytes, max_pixels: int) -> str:
    """Decode image content and return its canonical content type."""

    if not content:
        raise InvalidQuestionImageError("Image upload must not be empty")
    try:
        with Image.open(BytesIO(content)) as image:
            image_format = (image.format or "").upper()
            if image_format not in _ALLOWED_FORMATS:
                raise InvalidQuestionImageError(
                    "Only PNG and JPEG images are supported"
                )
            width, height = image.size
            if width <= 0 or height <= 0:
                raise InvalidQuestionImageError("Image dimensions are invalid")
            if width * height > max_pixels:
                raise InvalidQuestionImageError(
                    "Image dimensions exceed the allowed limit"
                )
            # Full decode detects truncated, corrupt, or malformed content.
            image.load()
    except InvalidQuestionImageError:
        raise
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        SyntaxError,
    ):
        # Fixed message only: never surface Pillow internals or image data.
        raise InvalidQuestionImageError(
            "Image content is invalid or unsupported"
        ) from None
    return _CONTENT_TYPES[image_format]


def _safe_error(kind: type[QuestionImageStorageError]) -> QuestionImageStorageError:
    """Return a fixed operational message, never the provider's raw text."""

    return kind("Question image storage operation failed")


class QuestionImageService:
    """Store, retrieve, and delete images through an injected abstraction."""

    def __init__(
        self,
        storage: QuestionImageStorage,
        *,
        environ: Mapping[str, str] | None = None,
        limits: QuestionImageLimits | None = None,
    ) -> None:
        self._storage = storage
        if limits is None:
            max_bytes, max_pixels = load_question_image_limits(environ)
            limits = QuestionImageLimits(max_bytes, max_pixels)
        self._limits = limits

    @property
    def max_upload_bytes(self) -> int:
        """Configured maximum accepted upload size."""

        return self._limits.max_bytes

    def validate(self, source: BinaryIO) -> tuple[bytes, str]:
        """Validate an upload stream and return its bytes and content type."""

        content = _read_bounded(source, self._limits.max_bytes)
        if len(content) > self._limits.max_bytes:
            raise InvalidQuestionImageError("Image upload exceeds the size limit")
        return content, _decode(content, self._limits.max_pixels)

    def store(self, source: BinaryIO) -> StoredImageReference:
        """Validate and store an upload, returning only an opaque identifier."""

        content, content_type = self.validate(source)
        # 32 random bytes encoded without punctuation: unguessable, unique,
        # and safe as an opaque storage key. Never derived from user input.
        identifier = secrets.token_urlsafe(32)
        try:
            self._storage.store_image(identifier, content, content_type)
        except Exception:
            # Typed and unexpected provider errors both become a fixed safe
            # message. A provider that creates an object before failing may
            # have left one behind; cleanup is best-effort and never masks the
            # original failure. The provider's message is never propagated.
            self._cleanup_failed_write(identifier)
            raise _safe_error(QuestionImageWriteError) from None
        return StoredImageReference(identifier=identifier)

    def _cleanup_failed_write(self, identifier: str) -> None:
        """Best-effort cleanup; never mask the original failure."""

        cleanup = getattr(self._storage, "cleanup_failed_write", None)
        if cleanup is None:
            return
        try:
            cleanup(identifier)
        except Exception:
            # The original operational failure is reported with a safe message.
            pass

    def retrieve(self, identifier: str) -> StoredQuestionImage:
        """Retrieve bytes through the controlled backend mechanism."""

        self._validate_identifier(identifier)
        try:
            return self._storage.retrieve_image(identifier)
        except Exception:
            # Typed and unexpected provider errors both become a fixed safe
            # message; the provider's text is never propagated.
            raise _safe_error(QuestionImageReadError) from None

    def delete(self, identifier: str) -> QuestionImageDeleteResult:
        """Delete an image; missing images are an explicit successful outcome."""

        self._validate_identifier(identifier)
        try:
            return self._storage.delete_image(identifier)
        except Exception:
            # Typed and unexpected provider errors both become a fixed safe
            # message; the provider's text is never propagated.
            raise _safe_error(QuestionImageDeleteError) from None

    @staticmethod
    def _validate_identifier(identifier: str) -> None:
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError("Storage identifier must be a non-empty string")
        if "/" in identifier or "\\" in identifier or ".." in identifier:
            raise ValueError("Storage identifier must be opaque")
