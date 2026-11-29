"""Provider-independent storage contract for optional question images.

This abstraction is deliberately separate from the retention-oriented
``storage_interface.py``: it adds store and retrieve operations and never
handles recording metadata or retention state. It selects no provider and
returns only opaque identifiers, never paths or public URLs.

The service generates each opaque identifier with a cryptographically secure
generator and passes it to the provider. Implementations must treat that
identifier as an opaque key: they must not derive paths from it, expose it as
a public URL, or combine it with caller-supplied filenames.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable


class QuestionImageDeleteOutcome(str, Enum):
    """Documented outcomes of one delete operation."""

    DELETED = "Deleted"
    ALREADY_ABSENT = "Already Absent"


@dataclass(frozen=True)
class QuestionImageDeleteResult:
    """Outcome of deleting an image by opaque identifier."""

    identifier: str
    outcome: QuestionImageDeleteOutcome

    @property
    def succeeded(self) -> bool:
        """Both outcomes are successful; absence is not a failure."""

        return True


@dataclass(frozen=True)
class StoredQuestionImage:
    """Bytes and non-sensitive metadata returned by a controlled retrieval."""

    identifier: str
    content: bytes
    content_type: str


class QuestionImageStorageError(Exception):
    """Base class for provider failures.

    Messages must stay operational: no paths, credentials, provider details,
    image bytes, or question content.
    """


class QuestionImageWriteError(QuestionImageStorageError):
    """A store operation failed; no usable reference may be returned."""


class QuestionImageReadError(QuestionImageStorageError):
    """A retrieve operation failed."""


class QuestionImageDeleteError(QuestionImageStorageError):
    """A delete operation failed; the object may still exist."""


@runtime_checkable
class QuestionImageStorage(Protocol):
    """Minimal operations required by the question-image service."""

    def store_image(
        self, identifier: str, content: bytes, content_type: str
    ) -> None:
        """Store validated bytes under the service-generated opaque identifier."""

        ...

    def retrieve_image(self, identifier: str) -> StoredQuestionImage:
        """Retrieve bytes through a controlled backend mechanism."""

        ...

    def delete_image(self, identifier: str) -> QuestionImageDeleteResult:
        """Delete an image; deleting an absent image is a successful no-op."""

        ...

    def cleanup_failed_write(self, identifier: str) -> None:
        """Best-effort removal of an object left by a failed store.

        Optional for providers that never create an object before success. The
        service calls this with the generated identifier when a store fails.
        Providers must not raise sensitive details from cleanup.
        """

        ...
