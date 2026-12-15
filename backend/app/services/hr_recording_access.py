"""HR-only, read-only recording access resolution for one attempt (Issue #176).

The service classifies webcam and screen independently using the approved
Issue #113 lifecycle:

* Recording -> available only when the provider confirms a live resource.
* Completed -> available only when the provider confirms finalized playback.
* Pending, Starting, Interrupted -> incomplete.
* Failed -> unavailable.
* Missing metadata -> absent.

A missing storage reference never creates a resource. Provider lookup errors fail
closed as unavailable. The service never changes attempt or recording state,
and never returns storage references, paths, URLs, credentials, or media bytes.
"""

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.assessment_attempt import AssessmentAttempt
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.services.user_session import AuthenticatedHR
from app.storage.recording_access_storage import (
    RecordingResourceStorage,
    RecordingResourceStorageError,
)

RECORDING_SOURCES = ("webcam", "screen")


class RecordingAccessError(Exception):
    """Base class for HR recording access resolution failures."""


class RecordingAccessForbiddenError(RecordingAccessError):
    """The caller does not hold one of the approved HR roles."""


class RecordingAccessAttemptNotFoundError(RecordingAccessError):
    """The requested assessment attempt does not exist."""


class RecordingAvailability(str, Enum):
    AVAILABLE = "available"
    INCOMPLETE = "incomplete"
    UNAVAILABLE = "unavailable"
    ABSENT = "absent"


class RecordingAccessMode(str, Enum):
    LIVE = "live"
    PLAYBACK = "playback"


@dataclass(frozen=True)
class RecordingSourceAccess:
    """Safe HR-facing classification for exactly one recording source."""

    source: str
    recording_id: int | None
    status: RecordingStatus | None
    availability: RecordingAvailability
    access_mode: RecordingAccessMode | None


@dataclass(frozen=True)
class AttemptRecordingAccess:
    """Read-only recording availability for one existing assessment attempt."""

    attempt_id: int
    sources: tuple[RecordingSourceAccess, RecordingSourceAccess]


def _authorize_hr_actor(actor: AuthenticatedHR) -> None:
    """Accept only the trusted identity returned by HR session validation."""

    if not isinstance(actor, AuthenticatedHR):
        raise RecordingAccessForbiddenError(
            "Only authenticated HR administrators may access recordings"
        )
    try:
        HRRole(actor.role)
    except (TypeError, ValueError):
        raise RecordingAccessForbiddenError(
            "Only authenticated HR administrators may access recordings"
        ) from None


def _resolve_source(
    *,
    source: str,
    recording: RecordingMetadata | None,
    storage: RecordingResourceStorage,
) -> RecordingSourceAccess:
    if recording is None:
        return RecordingSourceAccess(
            source=source,
            recording_id=None,
            status=None,
            availability=RecordingAvailability.ABSENT,
            access_mode=None,
        )

    status = recording.status
    reference = recording.storage_reference
    if status in (RecordingStatus.PENDING, RecordingStatus.STARTING, RecordingStatus.INTERRUPTED):
        availability = RecordingAvailability.INCOMPLETE
        mode = None
    elif status is RecordingStatus.FAILED:
        availability = RecordingAvailability.UNAVAILABLE
        mode = None
    elif status is RecordingStatus.RECORDING:
        if not isinstance(reference, str) or not reference.strip():
            availability = RecordingAvailability.UNAVAILABLE
            mode = None
        else:
            try:
                available = storage.has_live_resource(reference)
            except RecordingResourceStorageError:
                available = None
            availability = (
                RecordingAvailability.AVAILABLE
                if available is True
                else RecordingAvailability.UNAVAILABLE
            )
            mode = RecordingAccessMode.LIVE if available is True else None
    elif status is RecordingStatus.COMPLETED:
        if not isinstance(reference, str) or not reference.strip():
            availability = RecordingAvailability.INCOMPLETE
            mode = None
        else:
            try:
                finalized = storage.has_finalized_resource(reference)
            except RecordingResourceStorageError:
                finalized = None
            availability = (
                RecordingAvailability.AVAILABLE
                if finalized is True
                else (
                    RecordingAvailability.UNAVAILABLE
                    if finalized is None
                    else RecordingAvailability.INCOMPLETE
                )
            )
            mode = RecordingAccessMode.PLAYBACK if finalized is True else None
    else:
        # Unknown persisted values must never become playable.
        availability = RecordingAvailability.UNAVAILABLE
        mode = None

    return RecordingSourceAccess(
        source=source,
        recording_id=recording.id,
        status=status,
        availability=availability,
        access_mode=mode,
    )


def get_attempt_recording_access(
    db: Session,
    *,
    attempt_id: int,
    exam_id: int | None = None,
    actor: AuthenticatedHR,
    storage: RecordingResourceStorage,
) -> AttemptRecordingAccess:
    """Resolve webcam and screen availability for an authenticated HR caller.

    Authorization happens before existence lookup to avoid exposing whether an
    attempt id is valid to non-HR callers. The query scopes every metadata row
    to the requested attempt. The caller owns the read transaction.
    """

    _authorize_hr_actor(actor)

    attempt_query = select(AssessmentAttempt.id).where(
        AssessmentAttempt.id == attempt_id
    )
    if exam_id is not None:
        attempt_query = attempt_query.where(AssessmentAttempt.exam_id == exam_id)
    attempt_exists = db.scalar(attempt_query)
    if attempt_exists is None:
        raise RecordingAccessAttemptNotFoundError(
            f"Assessment attempt {attempt_id} does not exist"
        )

    rows = db.scalars(
        select(RecordingMetadata)
        .where(
            RecordingMetadata.attempt_id == attempt_id,
            RecordingMetadata.source.in_(RECORDING_SOURCES),
        )
        .order_by(RecordingMetadata.source.asc())
    ).all()
    by_source = {row.source: row for row in rows}

    return AttemptRecordingAccess(
        attempt_id=attempt_id,
        sources=tuple(
            _resolve_source(
                source=source,
                recording=by_source.get(source),
                storage=storage,
            )
            for source in RECORDING_SOURCES
        ),
    )
