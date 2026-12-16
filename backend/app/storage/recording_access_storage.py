"""Private storage contract used to authorize and stream HR recording media.

Implementations never expose a URL, filesystem path, credential, signed token,
or provider-specific object through an API response.
"""

from collections.abc import Iterator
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

    def finalized_size(self, reference: str) -> int | None:
        """Return the size of an available finalized resource, if present."""

        ...

    def stream_finalized_resource(
        self, reference: str, start: int, length: int, chunk_size: int = 1024 * 1024
    ) -> Iterator[bytes]:
        """Stream a bounded byte range without exposing its storage path."""

        ...
