"""Private filesystem implementation of the shared question-image contract."""

import os
import re
import secrets
from pathlib import Path

from app.storage.question_image_interface import (
    QuestionImageDeleteError,
    QuestionImageDeleteOutcome,
    QuestionImageDeleteResult,
    QuestionImageReadError,
    QuestionImageWriteError,
    StoredQuestionImage,
)

_IDENTIFIER = re.compile(r"^[A-Za-z0-9_-]{20,128}$")
_CONTENT_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
}
_EXTENSIONS = {extension: content_type for content_type, extension in _CONTENT_TYPES.items()}


class FileSystemQuestionImageStorage:
    """Store validated images under private, service-generated identifiers."""

    def __init__(self, directory: str | Path) -> None:
        self._directory = Path(directory).expanduser().resolve()

    def store_image(self, identifier: str, content: bytes, content_type: str) -> None:
        self._validate_identifier(identifier)
        extension = _CONTENT_TYPES.get(content_type)
        if extension is None:
            raise QuestionImageWriteError("Unsupported image content type")

        try:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary = self._directory / f".{identifier}.{secrets.token_hex(8)}.tmp"
            destination = self._directory / f"{identifier}{extension}"
            descriptor = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
            try:
                with os.fdopen(descriptor, "wb") as target:
                    target.write(content)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, destination)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise
        except OSError:
            raise QuestionImageWriteError(
                "Question image storage operation failed"
            ) from None

    def retrieve_image(self, identifier: str) -> StoredQuestionImage:
        self._validate_identifier(identifier)
        for extension, content_type in _EXTENSIONS.items():
            path = self._directory / f"{identifier}{extension}"
            try:
                file_stat = path.lstat()
            except FileNotFoundError:
                continue
            except OSError:
                raise QuestionImageReadError(
                    "Question image storage operation failed"
                ) from None
            if not path.is_file() or path.is_symlink():
                raise QuestionImageReadError(
                    "Question image storage operation failed"
                )
            try:
                content = path.read_bytes()
            except OSError:
                raise QuestionImageReadError(
                    "Question image storage operation failed"
                ) from None
            if len(content) != file_stat.st_size:
                raise QuestionImageReadError(
                    "Question image storage operation failed"
                )
            return StoredQuestionImage(identifier, content, content_type)
        raise QuestionImageReadError("Question image storage operation failed")

    def delete_image(self, identifier: str) -> QuestionImageDeleteResult:
        self._validate_identifier(identifier)
        deleted = False
        try:
            for extension in _EXTENSIONS:
                path = self._directory / f"{identifier}{extension}"
                try:
                    path.unlink()
                    deleted = True
                except FileNotFoundError:
                    continue
        except OSError:
            raise QuestionImageDeleteError(
                "Question image storage operation failed"
            ) from None
        return QuestionImageDeleteResult(
            identifier,
            QuestionImageDeleteOutcome.DELETED
            if deleted
            else QuestionImageDeleteOutcome.ALREADY_ABSENT,
        )

    def cleanup_failed_write(self, identifier: str) -> None:
        self._validate_identifier(identifier)
        for extension in _EXTENSIONS:
            path = self._directory / f"{identifier}{extension}"
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue

    @staticmethod
    def _validate_identifier(identifier: str) -> None:
        if not isinstance(identifier, str) or not _IDENTIFIER.fullmatch(identifier):
            raise ValueError("Image identifier is invalid")
