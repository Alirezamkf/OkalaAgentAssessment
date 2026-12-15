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
