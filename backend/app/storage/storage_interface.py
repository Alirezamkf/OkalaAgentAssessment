"""Provider-independent object storage abstraction for retention deletion.

This module defines the *only* storage contract the retention purge service is
allowed to depend on. It intentionally does not select, configure, or implement
a concrete provider: the project's video storage technology is still undecided
(see ``storage/README.md``), so a real provider must not be invented here.

Contract
--------
``ObjectStorage.delete_object`` removes the object identified by an opaque
storage reference that the database already holds. Implementations must be
**idempotent**: deleting an object that is already absent is a success, reported
as ``StorageDeleteOutcome.ALREADY_ABSENT`` rather than raised as an error. That
property is what makes a retention purge safely retryable after a partial
failure or a database rollback.

A genuine provider failure is raised as a ``StorageDeletionError`` subclass, so
the caller can distinguish "the object is gone" from "the object may still
exist". Callers must never treat a raised error as a successful deletion.
"""

from dataclasses import dataclass
from enum import Enum
from typing import Protocol, runtime_checkable


class StorageDeleteOutcome(str, Enum):
    """Result of a successful (idempotent) object deletion."""

    DELETED = "Deleted"
    ALREADY_ABSENT = "Already Absent"


@dataclass(frozen=True)
class StorageDeleteResult:
    """Outcome of deleting one object, including an already-absent object."""

    reference: str
    outcome: StorageDeleteOutcome

    @property
    def succeeded(self) -> bool:
        """Both outcomes are successful; absence is not a failure."""

        return True


class StorageError(Exception):
    """Base class for storage abstraction failures."""


class StorageDeletionError(StorageError):
    """A genuine provider failure; the object may still exist.

    The message must stay operational and must not include object content or
    candidate data.
    """


class StorageUnavailableError(StorageDeletionError):
    """The provider could not be reached; the operation is retryable."""


@runtime_checkable
class ObjectStorage(Protocol):
    """Minimal storage contract required by retention deletion."""

    def delete_object(self, reference: str) -> StorageDeleteResult:
        """Delete one object by its storage reference.

        Returns ``StorageDeleteResult`` when the object is deleted or was
        already absent. Raises ``StorageDeletionError`` for a genuine failure.
        """
        ...


def validate_storage_reference(reference: object) -> str:
    """Return a usable storage reference or raise ``ValueError``.

    References come from persisted metadata only. A blank or non-string value
    is rejected instead of being guessed or reconstructed.
    """

    if not isinstance(reference, str):
        raise ValueError("Storage reference must be a string")
    candidate = reference.strip()
    if not candidate:
        raise ValueError("Storage reference must not be blank")
    return candidate
