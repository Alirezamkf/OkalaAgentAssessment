"""Issue #196: independent question-image validation and storage tests.

All storage is an in-memory test double defined here. No production storage,
shared filesystem path, database, LLM, or external service is used. The service
is exercised directly; no HTTP route or candidate-facing delivery exists.
"""

from dataclasses import dataclass
from io import BytesIO
import logging

from PIL import Image
import pytest

from app.core.config import (
    DEFAULT_QUESTION_IMAGE_MAX_BYTES,
    DEFAULT_QUESTION_IMAGE_MAX_PIXELS,
    load_question_image_limits,
)
from app.storage.question_image_interface import (
    QuestionImageDeleteError,
    QuestionImageDeleteOutcome,
    QuestionImageDeleteResult,
    QuestionImageReadError,
    QuestionImageStorage,
    QuestionImageStorageError,
    QuestionImageWriteError,
    StoredQuestionImage,
)
from app.storage.question_image_service import (
    InvalidQuestionImageError,
    QuestionImageLimits,
    QuestionImageService,
)


# --- Test-only storage double ------------------------------------------------


@dataclass
class _StoredObject:
    content: bytes
    content_type: str


class MemoryQuestionImageStorage:
    """In-memory QuestionImageStorage implementation for isolated tests."""

    def __init__(self) -> None:
        self.objects: dict[str, _StoredObject] = {}
        self.store_calls: list[tuple[bytes, str]] = []
        self.retrieve_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.cleanup_calls: list[str | None] = []
        self.fail_store: Exception | None = None
        self.fail_retrieve: Exception | None = None
        self.fail_delete: Exception | None = None
        self.fail_cleanup: bool = False
        self.leave_partial_object: bool = False

    def store_image(
        self, identifier: str, content: bytes, content_type: str
    ) -> None:
        self.store_calls.append((content, content_type))
        if self.leave_partial_object:
            # Simulate an object created before the provider reports failure.
            self.objects[identifier] = _StoredObject(content, content_type)
        if self.fail_store is not None:
            raise self.fail_store
        self.objects[identifier] = _StoredObject(content, content_type)

    def retrieve_image(self, identifier: str) -> StoredQuestionImage:
        self.retrieve_calls.append(identifier)
        if self.fail_retrieve is not None:
            raise self.fail_retrieve
        stored = self.objects.get(identifier)
        if stored is None:
            raise QuestionImageStorageError("Image is not available")
        return StoredQuestionImage(
            identifier=identifier,
            content=stored.content,
            content_type=stored.content_type,
        )

    def delete_image(self, identifier: str) -> QuestionImageDeleteResult:
        self.delete_calls.append(identifier)
        if self.fail_delete is not None:
            raise self.fail_delete
        if self.objects.pop(identifier, None) is None:
            return QuestionImageDeleteResult(
                identifier, QuestionImageDeleteOutcome.ALREADY_ABSENT
            )
        return QuestionImageDeleteResult(
            identifier, QuestionImageDeleteOutcome.DELETED
        )

    def cleanup_failed_write(self, identifier: str) -> None:
        self.cleanup_calls.append(identifier)
        if self.fail_cleanup:
            raise QuestionImageStorageError("Cleanup unavailable")
        if identifier is not None:
            self.objects.pop(identifier, None)


def make_service(storage=None, **limits):
    resolved = QuestionImageLimits(
        max_bytes=limits.get("max_bytes", 5 * 1024 * 1024),
        max_pixels=limits.get("max_pixels", 20_000_000),
    )
    return QuestionImageService(
        storage or MemoryQuestionImageStorage(), limits=resolved
    )


def png_bytes(*, size=(8, 8), color=(12, 34, 56)) -> bytes:
    image = Image.new("RGB", size, color)
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg_bytes(*, size=(8, 8), color=(200, 100, 50)) -> bytes:
    image = Image.new("RGB", size, color)
    buffer = BytesIO()
    image.save(buffer, format="JPEG")
    return buffer.getvalue()


def upload(content: bytes, *, filename="question.png", mime="image/png"):
    """Upload object whose filename and MIME are deliberately untrusted."""

    return BytesIO(content)


# --- Configuration -----------------------------------------------------------


def test_default_limits_are_engineering_defaults_not_product_requirements():
    max_bytes, max_pixels = load_question_image_limits({})
    assert max_bytes == DEFAULT_QUESTION_IMAGE_MAX_BYTES
    assert max_pixels == DEFAULT_QUESTION_IMAGE_MAX_PIXELS


def test_limits_are_configurable_and_validated():
    max_bytes, max_pixels = load_question_image_limits(
        {
            "QUESTION_IMAGE_MAX_BYTES": "1024",
            "QUESTION_IMAGE_MAX_PIXELS": "4096",
        }
    )
    assert (max_bytes, max_pixels) == (1024, 4096)
    with pytest.raises(ValueError):
        load_question_image_limits({"QUESTION_IMAGE_MAX_BYTES": "0"})
    with pytest.raises(ValueError):
        load_question_image_limits({"QUESTION_IMAGE_MAX_PIXELS": "many"})


# --- Validation --------------------------------------------------------------


def test_valid_png_is_accepted():
    content = png_bytes()
    stored, content_type = make_service().validate(upload(content))
    assert stored == content
    assert content_type == "image/png"


def test_valid_jpeg_is_accepted():
    content = jpeg_bytes()
    stored, content_type = make_service().validate(upload(content))
    assert stored == content
    assert content_type == "image/jpeg"


def test_png_with_misleading_filename_and_mime_is_accepted_as_png():
    content = png_bytes()
    _, content_type = make_service().validate(
        upload(content, filename="answers.jpeg", mime="image/jpeg")
    )
    assert content_type == "image/png"


def test_jpeg_with_misleading_filename_and_mime_is_accepted_as_jpeg():
    content = jpeg_bytes()
    _, content_type = make_service().validate(
        upload(content, filename="question.png", mime="image/png")
    )
    assert content_type == "image/jpeg"


def test_unsupported_image_format_is_rejected():
    buffer = BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="GIF")
    with pytest.raises(InvalidQuestionImageError, match="PNG and JPEG"):
        make_service().validate(upload(buffer.getvalue(), filename="q.png"))


def test_arbitrary_non_image_bytes_are_rejected():
    with pytest.raises(InvalidQuestionImageError, match="invalid or unsupported"):
        make_service().validate(upload(b"not an image at all", filename="q.jpg"))


def test_truncated_image_is_rejected():
    content = png_bytes(size=(64, 64))[:40]
    with pytest.raises(InvalidQuestionImageError, match="invalid or unsupported"):
        make_service().validate(upload(content))


def test_empty_upload_is_rejected():
    with pytest.raises(InvalidQuestionImageError, match="must not be empty"):
        make_service().validate(upload(b""))


def test_oversized_upload_is_rejected():
    content = png_bytes()
    service = make_service(max_bytes=len(content) - 1)
    with pytest.raises(InvalidQuestionImageError, match="size limit"):
        service.validate(upload(content))


def test_upload_size_is_enforced_while_reading():
    class ExplodingStream:
        def __init__(self, content: bytes) -> None:
            self.content = content
            self.requested: list[int] = []

        def read(self, size: int = -1) -> bytes:
            self.requested.append(size)
            if size <= 0 or size > 33:
                raise AssertionError("read must stay within the bounded chunk size")
            # The service may request one byte beyond the limit to detect an
            # oversized upload; it must never request an unbounded read.
            returned = self.content[:size]
            self.content = self.content[size:]
            return returned

    content = b"x" * 100
    stream = ExplodingStream(content)
    service = make_service(max_bytes=32)
    with pytest.raises(InvalidQuestionImageError, match="size limit"):
        service.validate(stream)
    assert stream.requested
    assert max(stream.requested) <= 33


def test_excessive_pixel_dimensions_are_rejected():
    service = make_service(max_pixels=16)
    with pytest.raises(InvalidQuestionImageError, match="dimensions exceed"):
        service.validate(upload(png_bytes(size=(8, 8))))


# --- Identifiers and paths ---------------------------------------------------


def test_same_filename_uploaded_twice_produces_distinct_identifiers():
    service = make_service()
    first = service.store(upload(png_bytes(), filename="same.png"))
    second = service.store(upload(png_bytes(), filename="same.png"))
    assert first.identifier != second.identifier


def test_user_filename_cannot_influence_storage_path_or_identifier():
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    reference = service.store(
        upload(png_bytes(), filename="../../secrets/answer-key.png")
    )
    assert "/" not in reference.identifier
    assert "\\" not in reference.identifier
    assert "answer-key" not in reference.identifier
    assert list(storage.objects) == [reference.identifier]


def test_path_traversal_identifiers_are_rejected_before_storage_access():
    service = make_service()
    for identifier in ("../img-1", "a/b", "a\\b", "..", ""):
        with pytest.raises(ValueError):
            service.retrieve(identifier)
        with pytest.raises(ValueError):
            service.delete(identifier)


# --- Failure consistency -----------------------------------------------------


def test_storage_write_failure_does_not_return_a_reference():
    storage = MemoryQuestionImageStorage()
    storage.fail_store = QuestionImageStorageError("provider unavailable")
    service = make_service(storage)
    with pytest.raises(QuestionImageStorageError):
        service.store(upload(png_bytes()))
    assert storage.objects == {}


def test_partial_write_failure_is_cleaned_up():
    storage = MemoryQuestionImageStorage()
    storage.leave_partial_object = True
    storage.fail_store = QuestionImageStorageError("write interrupted")
    service = make_service(storage)
    with pytest.raises(QuestionImageStorageError):
        service.store(upload(png_bytes()))
    assert storage.objects == {}
    assert len(storage.cleanup_calls) == 1
    assert storage.cleanup_calls[0]


def test_cleanup_failure_does_not_mask_the_original_error():
    storage = MemoryQuestionImageStorage()
    storage.leave_partial_object = True
    storage.fail_store = QuestionImageStorageError("write interrupted")
    storage.fail_cleanup = True
    service = make_service(storage)
    with pytest.raises(QuestionImageWriteError):
        service.store(upload(png_bytes()))


def test_generated_identifier_is_unguessable_and_not_derived_from_filename():
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    first = service.store(upload(png_bytes(), filename="same.png"))
    second = service.store(upload(png_bytes(), filename="same.png"))
    assert first.identifier != second.identifier
    assert len(first.identifier) >= 32
    assert "same" not in first.identifier


# --- Retrieval and deletion --------------------------------------------------


def test_retrieval_returns_correct_bytes_and_safe_metadata():
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    content = jpeg_bytes()
    reference = service.store(upload(content, filename="private.png"))
    retrieved = service.retrieve(reference.identifier)
    assert retrieved.identifier == reference.identifier
    assert retrieved.content == content
    assert retrieved.content_type == "image/jpeg"
    assert storage.retrieve_calls == [reference.identifier]


def test_missing_image_retrieval_has_explicit_safe_behavior():
    service = make_service()
    with pytest.raises(QuestionImageReadError, match="storage operation failed"):
        service.retrieve("img-missing")


def test_deletion_works_through_the_abstraction():
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    reference = service.store(upload(png_bytes()))
    result = service.delete(reference.identifier)
    assert result.succeeded
    assert result.outcome is QuestionImageDeleteOutcome.DELETED
    assert reference.identifier not in storage.objects


def test_repeated_deletion_is_an_explicit_success():
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    reference = service.store(upload(png_bytes()))
    assert service.delete(reference.identifier).outcome is (
        QuestionImageDeleteOutcome.DELETED
    )
    second = service.delete(reference.identifier)
    assert second.succeeded
    assert second.outcome is QuestionImageDeleteOutcome.ALREADY_ABSENT


def test_provider_errors_do_not_expose_paths_credentials_or_content(caplog):
    storage = MemoryQuestionImageStorage()
    secret = "provider-key-abc123"
    internal_path = "C:\\secret\\storage-root"
    image_content = png_bytes(size=(32, 32), color=(201, 202, 203))
    storage.fail_store = QuestionImageStorageError(
        f"failed at {internal_path} with {secret}"
    )
    storage.fail_retrieve = QuestionImageStorageError(f"{secret} read denied")
    storage.fail_delete = QuestionImageStorageError(f"{internal_path} delete denied")
    service = make_service(storage)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(QuestionImageStorageError) as write_error:
            service.store(upload(image_content))
        reference = "opaque-missing-identifier"
        with pytest.raises(QuestionImageStorageError) as read_error:
            service.retrieve(reference)
        with pytest.raises(QuestionImageStorageError) as delete_error:
            service.delete(reference)

    for error in (write_error.value, read_error.value, delete_error.value):
        rendered = str(error)
        assert secret not in rendered
        assert internal_path not in rendered
        assert "201" not in rendered and "202" not in rendered
    assert secret not in caplog.text
    assert internal_path not in caplog.text


def test_service_does_not_log_image_bytes_or_question_content(caplog):
    storage = MemoryQuestionImageStorage()
    service = make_service(storage)
    question_text = "Question text that must never be logged"
    content = png_bytes()
    with caplog.at_level(logging.DEBUG):
        reference = service.store(upload(content, filename=question_text))
        service.retrieve(reference.identifier)
    assert question_text not in caplog.text
    assert repr(content) not in caplog.text


def test_storage_protocol_is_satisfied_by_test_double():
    assert isinstance(MemoryQuestionImageStorage(), QuestionImageStorage)


# --- Regression: decompression bombs and unexpected provider errors ----------


def test_decompression_bomb_becomes_typed_validation_error(monkeypatch):
    """Pillow's DecompressionBombError must not escape as an untyped error."""

    class BombImage:
        format = "PNG"
        size = (8, 8)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def load(self):
            raise Image.DecompressionBombError(
                "bomb at /secret/path with provider-key-abc123"
            )

    monkeypatch.setattr(
        "app.storage.question_image_service.Image.open",
        lambda _buffer: BombImage(),
    )
    with pytest.raises(InvalidQuestionImageError) as error:
        make_service().validate(upload(png_bytes()))
    rendered = str(error.value)
    assert "invalid or unsupported" in rendered
    assert "/secret/path" not in rendered
    assert "provider-key-abc123" not in rendered
    assert "DecompressionBomb" not in rendered


def test_unexpected_provider_exceptions_never_leak_messages():
    """Ordinary provider exceptions must become fixed safe errors."""

    secret = "provider-key-abc123"
    internal_path = "C:\\secret\\storage-root"
    leaky = RuntimeError(f"failed at {internal_path} with {secret}")

    storage = MemoryQuestionImageStorage()
    storage.fail_store = leaky
    storage.fail_retrieve = leaky
    storage.fail_delete = leaky
    service = make_service(storage)

    with pytest.raises(QuestionImageWriteError) as write_error:
        service.store(upload(png_bytes()))
    with pytest.raises(QuestionImageReadError) as read_error:
        service.retrieve("opaque-missing-identifier")
    with pytest.raises(QuestionImageDeleteError) as delete_error:
        service.delete("opaque-missing-identifier")

    for error in (write_error.value, read_error.value, delete_error.value):
        rendered = str(error)
        assert rendered == "Question image storage operation failed"
        assert secret not in rendered
        assert internal_path not in rendered


def test_typed_provider_errors_retain_their_intended_behavior():
    """Typed storage errors still map to the matching safe error types."""

    storage = MemoryQuestionImageStorage()
    storage.fail_store = QuestionImageStorageError("typed write failure")
    storage.fail_retrieve = QuestionImageStorageError("typed read failure")
    storage.fail_delete = QuestionImageStorageError("typed delete failure")
    service = make_service(storage)

    with pytest.raises(QuestionImageWriteError):
        service.store(upload(png_bytes()))
    with pytest.raises(QuestionImageReadError):
        service.retrieve("opaque-missing-identifier")
    with pytest.raises(QuestionImageDeleteError):
        service.delete("opaque-missing-identifier")
