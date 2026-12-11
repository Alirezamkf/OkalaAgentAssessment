"""Candidate-facing recording-session API contract for Issue #117.

The invitation token is the only credential. Attempt identifiers, storage
references, media bytes, candidate details, and assessment lifecycle fields are
never accepted or returned at this boundary.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import Field, SkipValidation, StrictInt, computed_field, field_validator

from app.models.recording_metadata import RecordingStatus
from app.schemas.base import StrictModel
from app.schemas.candidate_session_capability import (
    SessionCapabilityRequestFields,
    SessionCapabilityResponseFields,
)
from app.schemas.recording_session import RECORDING_SOURCES, RecordingSource, RecordingSourceResult

MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)
StrictNonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class CandidateRecordingSessionInputError(ValueError):
    """A fixed, non-sensitive request error."""


class CandidateRecordingSessionRequest(SessionCapabilityRequestFields):
    """Initialize one source or request one approved transition for that source.

    Omitting status initializes the source as Pending. Supplying status requests
    a transition from its currently persisted status. The backend validates the
    transition graph and remains authoritative.

    Issue #144 adds ``session_capability``, the browser-generated ownership
    credential. The browser makes it, persists it, and presents it; the Backend
    only checks its shape and compares its digest. It is inherited from
    ``SessionCapabilityRequestFields`` so the redaction of the value in
    ``repr()`` is defined once.
    """

    token: Annotated[str, SkipValidation]
    session_id: UUID
    source: RecordingSource
    status: RecordingStatus | None = None
    media_type: str | None = None
    file_size_bytes: StrictNonNegativeInt | None = None

    def __repr_args__(self):
        for name, value in super().__repr_args__():
            if name != "token":
                yield name, value


def validate_candidate_recording_session_request(
    request: CandidateRecordingSessionRequest,
) -> str:
    """Validate the bearer token and initialization/transition field pairing."""

    token = request.token
    if (
        not isinstance(token, str)
        or not MIN_TOKEN_LENGTH <= len(token) <= MAX_TOKEN_LENGTH
        or not _TOKEN_ALPHABET.issuperset(token)
    ):
        raise CandidateRecordingSessionInputError("Invalid recording session request")

    if request.status is None and (
        request.media_type is not None or request.file_size_bytes is not None
    ):
        raise CandidateRecordingSessionInputError("Invalid recording session request")

    return token


class CandidateRecordingRecoveryState(StrictModel):
    """Backend snapshot of the attempt-wide recording recovery window.

    ``session_id`` remains a logical correlation identifier. The invitation
    bearer token and resolved active attempt establish ownership; this response
    does not imply that a database session row or persisted session id exists.
    Internet connectivity is intentionally absent from recording pause state.
    """

    paused: bool
    open_sources: tuple[RecordingSource, ...]
    deadline_at: datetime | None
    remaining_seconds: StrictNonNegativeInt

    @field_validator("deadline_at")
    @classmethod
    def recovery_deadline_must_be_timezone_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Recovery deadline must be timezone-aware")
        return value


class CandidateRecordingSessionResponse(SessionCapabilityResponseFields):
    """Persisted source states without attempt identity or private metadata.

    Issue #144 adds ``session_capability`` as a permanently ``None`` compatibility
    slot. The browser already holds the capability it generated, so there is
    nothing for the Backend to hand back, and re-issuing one would recreate the
    exposure the browser-generated design removes. The key is retained so a
    client that still reads it does not break while the value it reads is never a
    credential.
    """

    session_id: UUID
    sources: tuple[RecordingSourceResult, ...]
    recovery: CandidateRecordingRecoveryState

    @field_validator("sources")
    @classmethod
    def sources_must_be_unique_and_supported(
        cls, value: tuple[RecordingSourceResult, ...]
    ) -> tuple[RecordingSourceResult, ...]:
        seen = [source.source for source in value]
        if len(seen) != len(set(seen)):
            raise ValueError("A source may appear only once")
        if any(source not in RECORDING_SOURCES for source in seen):
            raise ValueError("Unsupported recording source")
        return value

    def _ready(self, source: RecordingSource) -> bool:
        item = next((item for item in self.sources if item.source is source), None)
        return item is not None and item.is_ready

    @computed_field
    @property
    def webcam_ready(self) -> bool:
        """Whether the persisted webcam source is actively recording."""

        return self._ready(RecordingSource.WEBCAM)

    @computed_field
    @property
    def screen_ready(self) -> bool:
        """Whether the persisted screen-sharing source is actively recording."""

        return self._ready(RecordingSource.SCREEN)

    def _source(self, source: RecordingSource) -> RecordingSourceResult | None:
        return next((item for item in self.sources if item.source is source), None)

    @computed_field
    @property
    def missing_sources(self) -> tuple[RecordingSource, ...]:
        present = {item.source for item in self.sources}
        return tuple(source for source in RECORDING_SOURCES if source not in present)

    @computed_field
    @property
    def ready(self) -> bool:
        return not self.missing_sources and all(item.is_ready for item in self.sources)

    @computed_field
    @property
    def partially_initialized(self) -> bool:
        return sum(1 for item in self.sources if item.is_ready) == 1

    @computed_field
    @property
    def failed_sources(self) -> tuple[RecordingSource, ...]:
        return tuple(
            source
            for source in RECORDING_SOURCES
            if (item := self._source(source)) is not None
            and item.status is RecordingStatus.FAILED
        )

    @computed_field
    @property
    def not_ready_sources(self) -> tuple[RecordingSource, ...]:
        return tuple(
            source
            for source in RECORDING_SOURCES
            if (item := self._source(source)) is None or not item.is_ready
        )
