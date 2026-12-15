"""Secure, provider-independent access to finalized HR recording content."""

from dataclasses import dataclass
from enum import Enum
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.assessment_attempt import AssessmentAttempt
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.services.user_session import AuthenticatedHR
from app.storage.recording_access_storage import (
    RecordingContentNotFinalizedError,
    RecordingContentRangeError,
    RecordingContentRangeUnsupportedError,
    RecordingContentStorage,
    RecordingResourceStorageError,
    StoredRecordingContent,
)
from app.storage.storage_interface import validate_storage_reference


RECORDING_SOURCES = ("webcam", "screen")


class RecordingContentAccessError(Exception):
    """Base class for safe HR recording content access outcomes."""


class RecordingContentForbiddenError(RecordingContentAccessError):
    """The actor is not an authorized HR administrator."""


class RecordingContentNotFoundError(RecordingContentAccessError):
    """The attempt, exam, or requested recording resource does not exist."""


class RecordingContentUnavailableError(RecordingContentAccessError):
    """The requested recording is not a finalized playable resource."""


class RecordingContentInvalidRangeError(RecordingContentAccessError):
    """The requested inclusive byte range is invalid for this resource."""


class RecordingContentRangeNotSupportedError(RecordingContentAccessError):
    """The provider cannot serve partial content for this resource."""


class RecordingContentStorageFailureError(RecordingContentAccessError):
    """The provider failed without exposing internal details."""


@dataclass(frozen=True)
class RecordingContent:
    """Authorized stream plus safe response metadata for one recording source."""

    attempt_id: int
    recording_id: int
    source: str
    content_type: str
    content_length: int
    total_length: int
    range_start: int
    range_end: int
    body: Iterator[bytes]

    @property
    def partial(self) -> bool:
        return self.range_start != 0 or self.content_length != self.total_length


def _authorize(actor: AuthenticatedHR) -> None:
    if not isinstance(actor, AuthenticatedHR):
        raise RecordingContentForbiddenError(
            "Only authenticated HR administrators may access recordings"
        )
    try:
        HRRole(actor.role)
    except (TypeError, ValueError):
        raise RecordingContentForbiddenError(
            "Only authenticated HR administrators may access recordings"
        ) from None


def _validate_range(
    *,
    start: int | None,
    end: int | None,
    total_length: int,
) -> tuple[int, int]:
    if total_length <= 0:
        raise RecordingContentUnavailableError(
            "The finalized recording is not available"
        )
    if start is None and end is None:
        return 0, total_length - 1
    if start is None or start < 0 or end is not None and end < 0:
        raise RecordingContentInvalidRangeError("The requested byte range is invalid")
    resolved_end = total_length - 1 if end is None else end
    if start >= total_length or resolved_end < start or resolved_end >= total_length:
        raise RecordingContentInvalidRangeError("The requested byte range is invalid")
    return start, resolved_end


def get_finalized_recording_content(
    db: Session,
    *,
    exam_id: int,
    attempt_id: int,
    source: str,
    actor: AuthenticatedHR,
    storage: RecordingContentStorage,
    range_start: int | None = None,
    range_end: int | None = None,
) -> RecordingContent:
    """Authorize and open a finalized recording stream for HR playback.

    Only Completed metadata with an opaque persisted reference and a provider-
    confirmed finalized object can be served. Webcam and screen are resolved
    independently. This service is read-only and never returns storage references.
    """

    _authorize(actor)
    if source not in RECORDING_SOURCES:
        raise RecordingContentNotFoundError("Recording not found")

    attempt = db.scalar(
        select(AssessmentAttempt.id).where(
            AssessmentAttempt.id == attempt_id,
            AssessmentAttempt.exam_id == exam_id,
        )
    )
    if attempt is None:
        raise RecordingContentNotFoundError("Recording not found")

    recording = db.scalar(
        select(RecordingMetadata).where(
            RecordingMetadata.attempt_id == attempt_id,
            RecordingMetadata.source == source,
        )
    )
    if recording is None or recording.status is not RecordingStatus.COMPLETED:
        raise RecordingContentNotFoundError("Recording not found")

    try:
        reference = validate_storage_reference(recording.storage_reference)
    except ValueError:
        raise RecordingContentUnavailableError(
            "The finalized recording is not available"
        ) from None

    if (
        not isinstance(recording.media_type, str)
        or not recording.media_type.lower().startswith("video/")
    ):
        raise RecordingContentUnavailableError(
            "The finalized recording has an unsupported content type"
        )

    expected_length = recording.file_size_bytes
    if expected_length is not None and (
        not isinstance(expected_length, int)
        or isinstance(expected_length, bool)
        or expected_length <= 0
    ):
        raise RecordingContentUnavailableError(
            "The finalized recording is not available"
        )

    if range_start is not None and expected_length is None:
        raise RecordingContentInvalidRangeError(
            "Byte ranges require a known recording length"
        )
    if range_start is not None or range_end is not None:
        if expected_length is None:
            raise RecordingContentInvalidRangeError(
                "Byte ranges require a known recording length"
            )
        start, end = _validate_range(
            start=range_start, end=range_end, total_length=expected_length
        )
    else:
        start, end = (0, expected_length - 1) if expected_length is not None else (None, None)

    try:
        stored: StoredRecordingContent = storage.open_finalized_resource(
            reference,
            start=start,
            end=end,
        )
    except RecordingContentNotFinalizedError:
        raise RecordingContentUnavailableError(
            "The finalized recording is not available"
        ) from None
    except RecordingContentRangeUnsupportedError:
        raise RecordingContentRangeNotSupportedError(
            "Partial recording access is not supported"
        ) from None
    except RecordingContentRangeError:
        raise RecordingContentInvalidRangeError(
            "The requested byte range is invalid"
        ) from None
    except RecordingResourceStorageError:
        raise RecordingContentStorageFailureError(
            "Recording content could not be retrieved"
        ) from None

    try:
        iter(stored.body)
    except TypeError:
        raise RecordingContentStorageFailureError(
            "Recording content could not be retrieved"
        ) from None

    if (
        not isinstance(stored.content_type, str)
        or not stored.content_type.lower().startswith("video/")
        or not isinstance(stored.content_length, int)
        or isinstance(stored.content_length, bool)
        or stored.content_length <= 0
        or not isinstance(stored.total_length, int)
        or isinstance(stored.total_length, bool)
        or stored.total_length <= 0
        or not isinstance(stored.range_start, int)
        or not isinstance(stored.range_end, int)
        or stored.range_start < 0
        or stored.range_end < stored.range_start
        or stored.range_end >= stored.total_length
        or stored.content_length != stored.range_end - stored.range_start + 1
        or expected_length is not None and stored.total_length != expected_length
        or start is not None and stored.range_start != start
        or end is not None and stored.range_end != end
        or start is None and stored.range_start != 0
        or end is None and stored.range_end != stored.total_length - 1
        or stored.content_type.lower().split(";", 1)[0] != recording.media_type.lower().split(";", 1)[0]
    ):
        raise RecordingContentStorageFailureError(
            "Recording content could not be retrieved"
        )

    return RecordingContent(
        attempt_id=attempt_id,
        recording_id=recording.id,
        source=source,
        content_type=stored.content_type,
        content_length=stored.content_length,
        total_length=stored.total_length,
        range_start=stored.range_start,
        range_end=stored.range_end,
        body=stored.body,
    )


__all__ = [
    "RecordingContent",
    "RecordingContentAccessError",
    "RecordingContentForbiddenError",
    "RecordingContentNotFoundError",
    "RecordingContentUnavailableError",
    "RecordingContentInvalidRangeError",
    "RecordingContentRangeNotSupportedError",
    "RecordingContentStorageFailureError",
    "get_finalized_recording_content",
]
