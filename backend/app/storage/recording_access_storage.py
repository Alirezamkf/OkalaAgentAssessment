"""Provider-independent lookup contract for HR recording access.

Concrete storage providers are deliberately not selected here. The interface
returns availability only: it must never return a URL, filesystem path,
credential, signed token, or provider-specific object.
"""

from typing import Protocol, runtime_checkable


class RecordingResourceStorageError(Exception):
    """Base class for safe recording-resource lookup failures."""


class RecordingResourceUnavailableError(RecordingResourceStorageError):
    """The storage provider could not establish resource availability."""


@runtime_checkable
class RecordingResourceStorage(Protocol):
    """Read-only availability checks for the two recording access modes."""

    def has_live_resource(self, reference: str) -> bool:
        """Whether an active capture can be served by the live-media path.

        This is an availability check, not a media-delivery operation. A
        separate authenticated delivery service must authorize every request.
        """

        ...

    def has_finalized_resource(self, reference: str) -> bool:
        """Whether final storage consolidation is confirmed and playable.

        Implementations must return True only when the final playback object
        exists and storage finalization has completed successfully.
        """

        ...

from collections.abc import Iterator
from dataclasses import dataclass


class RecordingContentRangeError(RecordingResourceStorageError):
    """The requested byte range cannot be served by the storage resource."""


class RecordingContentRangeUnsupportedError(RecordingContentRangeError):
    """The storage provider does not support partial reads for this resource."""


class RecordingContentNotFinalizedError(RecordingResourceStorageError):
    """The resource is absent or its final storage operation is not complete."""


@dataclass(frozen=True)
class StoredRecordingContent:
    """Provider-neutral streaming result; contains no storage location or secret."""

    body: Iterator[bytes]
    content_type: str
    content_length: int
    total_length: int
    range_start: int
    range_end: int

    @property
    def partial(self) -> bool:
        """Whether this result represents a byte-range response."""
        return self.range_start != 0 or self.content_length != self.total_length


@runtime_checkable
class RecordingContentStorage(Protocol):
    """Provider-independent, finalized-only streaming storage contract.

    Implementations must atomically verify finalized-object availability and
    open a streaming reader. They must not return URLs, paths, credentials, or
    load the complete object into application memory. Range bounds are inclusive.
    """

    def open_finalized_resource(
        self,
        reference: str,
        *,
        start: int | None = None,
        end: int | None = None,
    ) -> StoredRecordingContent:
        """Open a finalized object, optionally returning an inclusive byte range.

        Raise RecordingContentNotFinalizedError when the object is absent or
        finalization is incomplete, RecordingContentRangeError for invalid
        ranges, and RecordingResourceStorageError for provider failures.
        """
        ...
