"""Issue #116: manage recording session metadata for one assessment attempt.

Scope
-----
This service owns persistence of ``RecordingMetadata`` rows and the transitions
of their ``status``. It creates one row per required source for an eligible
attempt, reuses that row on every retry and reconnection, and validates every
status change against the approved six-value lifecycle.

It does not capture media, upload or stream bytes, select or configure a storage
provider, expose an endpoint, run an assessment timer, assemble or transcode
segments, or transition ``AssessmentAttempt.status``. Assessment startup
orchestration belongs to Issue #120, which is the only caller allowed to move an
attempt to ``In Progress``.

Authority
---------
The approved PRD governs this service:

* Section 5.2 (page 4), step 6: "with the start of the server timer, both
  recordings and the first question become active together". Recording is two
  independent sources activated as one coordinated session.
* FR-14 (page 7): without working camera *and* screen sharing the start is not
  possible. DD-08 (page 16) confirms microphone consent and capture are not
  requested, so ``microphone`` is not a representable source.
* FR-18 (page 8): the camera stream and the screen stream are recorded
  *separately*, from the moment of start until the final state. That is why each
  source carries its own row and its own status.
* FR-23 (page 8) and DD-09 (page 16): a camera or screen stop longer than 120
  seconds marks the *attempt* ``Interrupted``. A single source interruption is
  therefore not an attempt transition, and this service never writes
  ``AssessmentAttempt.status``.

The six statuses and their transitions are not redefined here. They are
``app.models.recording_metadata.RecordingStatus``, the single source of truth
established by Issue #19 and confirmed by Issue #113. This module adds no alias,
no additional status, and no alternate lifecycle.

Why failure has no free-text reason
-----------------------------------
``RecordingMetadata`` has no failure-reason column, and Issue #113 deliberately
declined to add one: a free-text reason would be a second, unapproved failure
vocabulary and a place for internal detail to leak. Source-specific failure is
therefore represented by the terminal ``Failed`` status on that source's row,
which is exactly what Issue #116 asks for ("preserve source-specific failure
information only through approved, existing fields/contracts"). No column,
migration, or event type is added.

Transaction ownership
---------------------
The caller owns the transaction. This service flushes but never commits and
never rolls back the caller's transaction, matching Issue #110's preparation
service. Each mutating operation wraps its insert in a SAVEPOINT so a uniqueness
race cannot poison the caller's transaction, and so a failed operation discards
only its own work.

Concurrency
-----------
Every mutating operation takes ``SELECT ... FOR UPDATE`` on the attempt row
before reading or writing source metadata. Issue #112 establishes the lock order
exam -> invitation -> attempt for later lifecycle work; this service takes only
the attempt lock, which is the last step of that order and therefore cannot
deadlock against a caller that already holds the earlier locks.

The ``uq_recording_metadata_attempt_source`` unique constraint remains the final
database-level guarantee. SQLite ignores ``FOR UPDATE``, so only the PostgreSQL
integration tests prove that two concurrent initializations serialize; the
SQLite tests prove the logic and the savepoint recovery path.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.schemas.recording_session import (
    RECORDING_SOURCES,
    RecordingInitializationRequest,
    RecordingSessionResponse,
    RecordingSource,
    RecordingSourceResult,
)


class RecordingSessionError(Exception):
    """Base class for recording session service failures."""


class AttemptNotEligibleError(RecordingSessionError):
    """The attempt does not exist, or is in a state that cannot hold recording.

    Raised for a missing attempt and for every terminal attempt status. It is a
    fail-closed error: the caller sees the refusal instead of a guessed row.
    """


class SourceNotInitializedError(RecordingSessionError):
    """A status update was requested for a source that has no metadata row.

    Initialization must create the row first. A transition on an absent row
    would silently invent a lifecycle that never started.
    """


class InvalidRecordingTransitionError(RecordingSessionError):
    """The requested status change is not one of the approved transitions."""


class InvalidRecordingMetadataError(RecordingSessionError):
    """A supplied media type or size is not representable on the row."""


def retry_failed_source(
    db: Session,
    attempt_id: int,
    source: RecordingSource,
) -> RecordingMetadata:
    """Reset one failed initial source for retry on the same Not Started attempt."""

    attempt = _load_eligible_attempt(db, attempt_id)
    if attempt.status is not AttemptStatus.NOT_STARTED:
        raise InvalidRecordingTransitionError(
            "Initial recording retry requires a Not Started attempt"
        )
    recording = _find_source(db, attempt_id, source)
    if recording is None:
        raise SourceNotInitializedError(
            f"Recording source {source.value} is not initialized for attempt {attempt_id}"
        )
    if recording.status is not RecordingStatus.FAILED:
        if recording.status is RecordingStatus.STARTING:
            return recording
        raise InvalidRecordingTransitionError(
            f"Initial recording retry requires a Failed source, got {recording.status.value}"
        )

    recording.status = RecordingStatus.STARTING
    recording.started_at = None
    recording.ended_at = None
    recording.media_type = None
    recording.file_size_bytes = None
    db.flush()
    return recording


# An attempt may hold recording metadata while Not Started (initialization
# happens before the start gate) and while In Progress (a source may be
# interrupted and recovered during a live attempt). Issue #116 requires both:
# initial creation must be compatible with Not Started, and a legitimate source
# update must not be refused merely because the attempt is already In Progress.
#
# Every terminal status is excluded. FR-23 and DD-09 make Interrupted a terminal
# attempt state for a stop longer than 120 seconds, and Issue #112's
# ``Not Startable`` outcome treats Submitted, Timed Out, Interrupted, and
# Cancelled as states from which startup is impossible. Recording metadata may
# not be created or advanced for an attempt that can no longer record.
ELIGIBLE_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
    }
)


class RecordingSessionOutcome(str, Enum):
    """Internal service outcomes; never serialize these as a public contract."""

    INITIALIZED = "Initialized"
    ALREADY_INITIALIZED = "Already Initialized"
    UPDATED = "Updated"
    UNCHANGED = "Unchanged"


@dataclass(frozen=True)
class RecordingSourceInitialization:
    """The result of initializing one source.

    ``created`` distinguishes a fresh row from a reused one, so a caller can tell
    a first initialization from an idempotent retry without comparing ids.
    """

    outcome: RecordingSessionOutcome
    recording: RecordingMetadata

    @property
    def created(self) -> bool:
        """Whether this call created the row rather than reusing an existing one."""

        return self.outcome is RecordingSessionOutcome.INITIALIZED


@dataclass(frozen=True)
class RecordingSessionState:
    """The persisted session state of one attempt, with both required sources.

    ``session`` is present only when both required rows exist. Issue #113's
    ``RecordingSessionResponse`` refuses a missing source, so an incomplete
    session is reported through ``missing_sources`` instead of a half-built
    response. That keeps "one source is not ready" (a real partial
    initialization, where both rows exist) distinct from "one source has no row
    at all", which Issue #112 models as ``StartupSourceReadiness.MISSING``.
    """

    attempt_id: int
    session_id: UUID
    sources: tuple[RecordingMetadata, ...]
    missing_sources: tuple[str, ...]
    session: RecordingSessionResponse | None

    @property
    def complete(self) -> bool:
        """Whether both required sources have a persisted row."""

        return not self.missing_sources

    @property
    def ready(self) -> bool:
        """Whether both sources are ``Recording``; false for an incomplete session."""

        return self.session is not None and self.session.ready


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset, so this is normally a no-op. SQLite drops
    ``tzinfo`` on the way out, and the service always writes UTC, so a naive value
    read back from SQLite is attached to UTC rather than guessed at. This keeps
    the Issue #113 result schemas, which require aware timestamps, usable on both
    dialects.
    """

    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _is_duplicate_source_violation(error: IntegrityError) -> bool:
    """Recognize only the one-row-per-(attempt, source) constraint."""

    original = error.orig
    diagnostic = getattr(original, "diag", None)
    if getattr(diagnostic, "constraint_name", None) == "uq_recording_metadata_attempt_source":
        return True
    message = str(original).lower()
    return (
        "unique constraint failed: recording_metadata.attempt_id, recording_metadata.source"
        in message
        or "uq_recording_metadata_attempt_source" in message
    )


def _load_eligible_attempt(
    db: Session,
    attempt_id: int,
) -> AssessmentAttempt:
    """Lock and return the attempt, refusing one that cannot hold recording.

    The row lock serializes concurrent initialization and status updates for the
    same attempt on PostgreSQL. It is taken before any source metadata is read so
    two callers cannot both observe "no row" and both insert.
    """

    attempt = db.scalar(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
    )
    if attempt is None:
        raise AttemptNotEligibleError(f"Assessment attempt {attempt_id} does not exist")
    if attempt.status not in ELIGIBLE_ATTEMPT_STATUSES:
        raise AttemptNotEligibleError(
            "Assessment attempt "
            f"{attempt_id} is {attempt.status.value} and cannot hold recording metadata"
        )
    return attempt


def _find_source(
    db: Session,
    attempt_id: int,
    source: RecordingSource,
) -> RecordingMetadata | None:
    """Return the single metadata row for one attempt and source, if any."""

    return db.scalar(
        select(RecordingMetadata).where(
            RecordingMetadata.attempt_id == attempt_id,
            RecordingMetadata.source == source.value,
        )
    )


def _to_result(recording: RecordingMetadata) -> RecordingSourceResult:
    """Project a persisted row onto the Issue #113 per-source result.

    ``storage_reference`` is deliberately not projected: it is the private
    location of a candidate's recording and is the one field Issue #113's
    boundary exists to keep out.
    """

    return RecordingSourceResult(
        source=RecordingSource(recording.source),
        status=recording.status,
        started_at=_as_utc(recording.started_at),
        ended_at=_as_utc(recording.ended_at),
        media_type=recording.media_type,
        file_size_bytes=recording.file_size_bytes,
    )


def initialize_source(
    db: Session,
    request: RecordingInitializationRequest,
) -> RecordingSourceInitialization:
    """Create the metadata row for one source, or reuse the existing one.

    Idempotency: a second initialization for the same ``(attempt_id, source)``
    returns the existing row unchanged and creates nothing. That covers a retried
    request and a reconnecting source, both of which Issue #116 requires to reuse
    the original row rather than add a second final metadata row.

    A new row starts ``Pending``, which is the approved meaning "metadata exists;
    capture has not started". The service does not advance it to ``Starting`` or
    ``Recording`` here: those are separate, validated transitions, and the startup
    gate in Issue #120 must observe them explicitly.

    The insert runs inside a SAVEPOINT. If a concurrent caller wins the
    ``uq_recording_metadata_attempt_source`` race, the savepoint is rolled back,
    the winner is re-read, and that row is returned. The caller's transaction is
    left usable and no partial session state survives.
    """

    _load_eligible_attempt(db, request.attempt_id)

    existing = _find_source(db, request.attempt_id, request.source)
    if existing is not None:
        return RecordingSourceInitialization(
            RecordingSessionOutcome.ALREADY_INITIALIZED, existing
        )

    recording = RecordingMetadata(
        attempt_id=request.attempt_id,
        source=request.source.value,
        status=RecordingStatus.PENDING,
    )

    try:
        with db.begin_nested():
            db.add(recording)
            db.flush()
    except IntegrityError as error:
        if not _is_duplicate_source_violation(error):
            raise
        winner = _find_source(db, request.attempt_id, request.source)
        if winner is None:
            raise
        return RecordingSourceInitialization(
            RecordingSessionOutcome.ALREADY_INITIALIZED, winner
        )

    return RecordingSourceInitialization(RecordingSessionOutcome.INITIALIZED, recording)


def transition_source(
    db: Session,
    attempt_id: int,
    source: RecordingSource,
    target: RecordingStatus,
    *,
    media_type: str | None = None,
    file_size_bytes: int | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> RecordingMetadata:
    """Apply one approved status transition to a source's existing row.

    Idempotency: asking for the status the row already has is a no-op that
    returns the row unchanged and does not read the clock. It never bypasses
    validation, because a request for a *different* status still has to be one of
    the approved transitions, and supplied metadata is validated even when the
    status already matches.

    Validation order is deliberate: the transition graph is checked first, then
    optional metadata, and only then the same-status early return. That keeps an
    invalid status change reporting ``InvalidRecordingTransitionError`` while
    still refusing an invalid media type or a negative size on a repeated
    same-status request.

    The row must already exist; initialization is the only operation that creates
    metadata. ``media_type`` and ``file_size_bytes`` are optional and are
    validated through Issue #113's ``RecordingSourceResult`` so the media-type
    pattern and the non-negative size rule are enforced in one place rather than
    duplicated here.

    The recording clock is server-owned. ``started_at`` is set the first time a
    source reaches ``Recording`` and is never overwritten, so recovery from
    ``Interrupted`` back to ``Recording`` keeps the original start instant.
    ``ended_at`` is set only on the terminal ``Completed`` and ``Failed``
    statuses. An interruption sets neither: the source is expected to return.

    ``AssessmentAttempt.status`` is never written. FR-23 makes an interruption
    longer than 120 seconds an attempt-level decision owned by the interruption
    service, and Issue #120 owns activation.
    """

    _load_eligible_attempt(db, attempt_id)

    recording = _find_source(db, attempt_id, source)
    if recording is None:
        raise SourceNotInitializedError(
            f"Recording source {source.value} is not initialized for attempt {attempt_id}"
        )

    # The transition graph is checked first so an invalid status change keeps
    # raising ``InvalidRecordingTransitionError`` regardless of the metadata it
    # carries. A same-status request is not a graph edge, so it is skipped here.
    if recording.status is not target and not recording.status.can_transition_to(target):
        raise InvalidRecordingTransitionError(
            f"Invalid recording status transition: {recording.status.value} -> {target.value}"
        )

    # Optional metadata is validated before the same-status early return, so a
    # repeated request cannot smuggle an invalid media type or a negative size
    # past validation simply because the status already matches. Validation is
    # read-only, so it does not disturb the idempotent no-op below.
    if media_type is not None or file_size_bytes is not None:
        _validate_optional_metadata(source, target, media_type, file_size_bytes)

    if recording.status is target:
        return recording

    now = _as_utc((now_fn or _utc_now)())

    if target is RecordingStatus.RECORDING and recording.started_at is None:
        recording.started_at = now
    if target in (RecordingStatus.COMPLETED, RecordingStatus.FAILED):
        recording.ended_at = now
    if media_type is not None:
        recording.media_type = media_type
    if file_size_bytes is not None:
        recording.file_size_bytes = file_size_bytes

    recording.transition_to(target)
    db.flush()
    return recording


def _validate_optional_metadata(
    source: RecordingSource,
    target: RecordingStatus,
    media_type: str | None,
    file_size_bytes: int | None,
) -> None:
    """Validate optional capture metadata against the Issue #113 result schema.

    Reusing the schema keeps the media-type pattern, the 100-character bound, and
    the non-negative size rule in the single place Issue #113 defined them.
    """

    try:
        RecordingSourceResult(
            source=source,
            status=target,
            media_type=media_type,
            file_size_bytes=file_size_bytes,
        )
    except ValidationError as error:
        raise InvalidRecordingMetadataError(
            f"Invalid recording metadata for source {source.value}: {error}"
        ) from error


def get_session(
    db: Session,
    attempt_id: int,
    session_id: UUID,
) -> RecordingSessionState:
    """Return the persisted session state for one attempt.

    A read-only operation: it takes no lock and writes nothing. ``session_id`` is
    the logical correlation identifier from Issue #113; it is not persisted and
    is echoed back so the caller can match the result to its request.
    """

    sources = tuple(
        recording
        for recording in (
            _find_source(db, attempt_id, source) for source in RECORDING_SOURCES
        )
        if recording is not None
    )

    present = {recording.source for recording in sources}
    missing = tuple(
        source.value
        for source in RECORDING_SOURCES
        if source.value not in present
    )

    session = None
    if not missing:
        session = RecordingSessionResponse(
            session_id=session_id,
            attempt_id=attempt_id,
            sources=tuple(
                _to_result(recording)
                for recording in sorted(
                    sources,
                    key=lambda row: RECORDING_SOURCES.index(RecordingSource(row.source)),
                )
            ),
        )

    return RecordingSessionState(
        attempt_id=attempt_id,
        session_id=session_id,
        sources=sources,
        missing_sources=missing,
        session=session,
    )
