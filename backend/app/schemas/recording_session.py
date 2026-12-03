"""Issue #113: recording initialization and session schemas.

Scope
-----
This module defines the *shape* of recording initialization and of the logical
recording session that belongs to one assessment attempt. It performs no capture,
opens no transaction, takes no lock, writes no ``RecordingMetadata`` row,
transitions no status, selects no storage provider, and exposes no endpoint. The
initialization service that persists rows, the interruption/recovery service, and
the startup orchestration that consumes the readiness conclusion all belong to
later issues.

The approved PRD governs this contract:

* Section 5.2 (page 4), step 5: the candidate is granted camera and screen
  sharing; step 6: "with the start of the server timer, both recordings and the
  first question become active together". Recording is therefore two independent
  sources activated as one coordinated session, not one stream.
* FR-14 (page 7): without working camera *and* screen sharing the start is not
  possible, and microphone is not requested. DD-08 (page 16) repeats that
  microphone consent and capture are not requested.
* FR-16 (page 8): if camera or screen sharing is not established, the Start
  button is inactive and the earlier steps do not count as completed.
* FR-18 (page 8): the camera stream and the screen stream are recorded
  *separately*, from the moment of start until the final state. That is why this
  contract models two sources with independent status rather than one recording.
* FR-23 (page 8) and DD-09 (page 16): a camera or screen stop longer than 120
  seconds marks the attempt ``Interrupted`` with incomplete recording; a shorter
  stop is recorded as a gap and added to the deadline. A single source
  interruption therefore does not by itself change ``AssessmentAttempt.status``,
  and this module introduces no recording-specific attempt status.
* Section 9 (page 12): a start without camera or screen sharing is announced as
  impossible. The refusal is uniform, so no distinguishable refusal vocabulary is
  modelled here.
* NFR-08 (page 13): the full link token never reaches support logs. Nothing in
  this contract carries a token.
* NFR-10 (page 13): English status names live in data and reports only. The
  values below are internal names; the candidate-facing wording is Persian and
  belongs to the Frontend.

Why the six statuses are not redefined here
-------------------------------------------
The approved Recording Status Contract fixes exactly six values and
their transitions. Issue #19 implements these values in the ORM as
``app.models.recording_metadata.RecordingStatus`` and declares the
``ck_recording_metadata_status_allowed`` constraint.

However, the current database migration does not create that status constraint.
PostgreSQL therefore does not enforce the six approved values at the database
level.

This schema imports the ORM enum directly and validates the six approved values
at the schema boundary. The missing database constraint is documented separately
and must be addressed by a dedicated migration issue. This module defines no
second status vocabulary, no alias, and no extra lifecycle value.

Why the session identifier is not persisted
-------------------------------------------
Issue #113 asks for a recording session identifier. The existing ORM has no
recording-session table and no session column: one attempt has at most one
``RecordingMetadata`` row per source, keyed by ``uq_recording_metadata_attempt_source``.
Adding a table or a column would be a migration, and this issue is schema work.

``session_id`` is therefore a *logical correlation identifier* only. It groups the
two per-source results of one initialization exchange so a caller can tell that
the webcam result and the screen result belong together. It is not stored, not
looked up, and not a foreign key; nothing in this contract asserts that a session
row exists. If a later issue decides a persisted session entity is required, that
decision needs its own migration and its own review, and this identifier can then
be promoted to it without changing the shape of these results.

Why there is no storage reference
---------------------------------
``RecordingMetadata`` carries ``storage_reference``, and that column is exactly
what must not cross this boundary: it is the private location of a candidate's
recording. The per-source result therefore exposes only the operational metadata
the session contract needs — status, timestamps, media type, and size — and never
the storage reference, a provider name, a bucket, a credential, or a path. The
``media_type`` field is validated as a media type rather than a free string
precisely so a path cannot be smuggled into it.

Boundary with Issue #112 and Issue #120
---------------------------------------
Issue #112 defines the startup orchestration contract and its readiness rule:
both required sources must independently be persisted as ``Recording`` before the
attempt may move to ``In Progress``. This module supplies the per-source status
that rule is derived from, and it does not restate the rule.

The two modules stay decoupled on purpose. This one does not import
``assessment_startup_orchestration``, because the recording domain does not depend
on the startup contract; ``StartupSourceReadiness.from_recording_status`` already
maps a ``RecordingStatus`` (or its absence) to the readiness conclusion, so the
mapping is total in that direction. ``backend/tests/test_recording_session_schemas.py``
proves the two agree for every one of the six statuses, which is what keeps them
consistent without an import.

Issue #120 owns the orchestration service: it resolves the attempt, concludes
readiness, calls initialization, and performs the transition. Nothing here
transitions an attempt, and no readiness value in this module is accepted from a
client.
"""

import re
from datetime import datetime
from enum import Enum
from typing import Annotated
from uuid import UUID

from pydantic import Field, StrictInt, computed_field, field_validator, model_validator

from app.models.recording_metadata import RecordingStatus
from app.schemas.base import StrictModel


class RecordingSource(str, Enum):
    """The two recording sources required for an assessment attempt.

    The values are the only ones ``ck_recording_metadata_source_allowed`` permits,
    and they match ``RecordingMetadata.source`` exactly. FR-14 (page 7) and DD-08
    (page 16) request no microphone, so ``microphone`` is not a member and cannot
    be represented: an enum field rejects it rather than treating it as an unknown
    string to be filtered later.

    This is a ``str`` enum, so a member compares equal to its persisted value and
    can be passed wherever the startup contract expects a source name.
    """

    WEBCAM = "webcam"
    SCREEN = "screen"


# The required sources, in the approved order. Both are required: FR-14 (page 7)
# makes camera and screen sharing jointly necessary, and FR-18 (page 8) records
# them separately. The order is used wherever a deterministic listing is needed
# (unready sources, failed sources) so two callers never disagree on ordering.
RECORDING_SOURCES: tuple[RecordingSource, RecordingSource] = (
    RecordingSource.WEBCAM,
    RecordingSource.SCREEN,
)

# A real positive integer, with no coercion. ``PositiveInt`` would accept ``True``
# as ``1`` and ``"17"`` as ``17``, so a boolean or a string could stand in for a
# database identifier. This mirrors ``StrictPositiveInt`` in
# ``candidate_assessment_start``, ``assessment_startup_orchestration``, and
# ``exam_template_question_update``.
StrictPositiveInt = Annotated[StrictInt, Field(gt=0)]

# ``RecordingMetadata.media_type`` is ``String(100)``. The schema applies the same
# bound so a value that cannot be persisted is refused at the boundary instead of
# failing at flush time.
MAX_MEDIA_TYPE_LENGTH = 100

# A media type is ``type/subtype``, optionally followed by ``;`` and parameters.
# The parameter section is allowed because that is what a browser's
# ``MediaRecorder`` actually reports (``video/webm;codecs=vp8,opus``), and refusing
# the real value would make the contract unusable. Both parts stay narrow on
# purpose: this is what keeps a storage path out of the only free-text field in
# the contract. ``/var/recordings/17/webcam.webm``, ``C:\\recordings\\17.webm``,
# and ``s3://bucket/key`` all fail it, because none of them is ``type/subtype``
# with a parameter section.
_MEDIA_TYPE_PATTERN = re.compile(
    r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+"
    r"(?:[ \t]*;[ \t]*[A-Za-z0-9!#$&^_.+*=-]+"
    r"(?:=[A-Za-z0-9!#$&^_.+*=-]+(?:,[A-Za-z0-9!#$&^_.+*=-]+)*)?)*"
)


class RecordingInitializationOutcome(str, Enum):
    """How one source's initialization ended, as a three-way classification.

    This is not a second lifecycle. It is a *projection* of the six approved
    ``RecordingStatus`` values onto the three outcomes Issue #113 asks the schemas
    to represent, and it is derived from the status rather than supplied
    independently, so the two can never contradict each other.

    ``PENDING``
        The metadata row exists and capture has not started. Initialization
        created the row; the source is not capturing yet.

    ``INITIALIZED``
        Capture startup was accepted for this source. ``Starting`` (startup in
        progress), ``Recording`` (capturing), ``Interrupted`` (was capturing,
        temporarily unavailable), and ``Completed`` (capture ended successfully)
        all belong here: in every one of them the row was initialized. Whether the
        source is *ready* is a separate question answered by
        ``RecordingSourceResult.is_ready``, and only ``Recording`` is ready.

    ``FAILED``
        The source irrecoverably failed for this recording attempt, which is the
        terminal ``Failed`` status.

    ``Interrupted`` and ``Completed`` are therefore initialized but not ready,
    which is exactly the distinction Issue #112's readiness gate needs: a source
    that already finished is not capturing, and a source that was interrupted has
    to return to ``Recording`` before startup may proceed.
    """

    PENDING = "Pending"
    INITIALIZED = "Initialized"
    FAILED = "Failed"

    @classmethod
    def from_recording_status(
        cls, status: RecordingStatus
    ) -> "RecordingInitializationOutcome":
        """Classify one persisted recording status.

        The mapping is total over the six approved values, so no status can fall
        through and no outcome has to be guessed.
        """

        if status is RecordingStatus.PENDING:
            return cls.PENDING
        if status is RecordingStatus.FAILED:
            return cls.FAILED
        return cls.INITIALIZED


# A real non-negative integer, with no coercion, mirroring
# ``ck_recording_metadata_file_size_non_negative``. ``True`` is not a byte count.
StrictNonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class RecordingInitializationRequest(StrictModel):
    """A request to initialize one recording source within a logical session.

    Fields
    ------
    ``attempt_id``
        The prepared attempt the recording belongs to (Issue #110). It is the
        attempt's own id; the candidate, invitation, and exam are resolved from it
        by backend services and are never supplied by the caller.

    ``session_id``
        The logical correlation identifier for this initialization exchange. It
        groups the webcam result and the screen result of one session. It is not
        persisted and is not a foreign key; see the module docstring.

    ``source``
        Exactly one of ``webcam`` or ``screen``. A per-source request carries one
        source, so a caller cannot ask for both in one call and cannot name a
        third.

    Unknown fields are rejected, which is what refuses a smuggled
    ``status``, ``is_ready``, ``recording_status``, ``storage_reference``,
    ``storage_provider``, ``bucket``, ``credential``, ``token``, or
    ``candidate_id`` without naming any of them. That is deliberate: FR-16
    (page 8) makes readiness a server-side conclusion, so a client that could
    assert its own status or readiness would be replacing the backend's checks
    with its own claim. Storage location is also undecided by the PRD, so no
    provider or path may enter through this contract.

    The request carries no timestamp. The server records the recording clock, for
    the same reason FR-17 (page 8) makes the server the authority for the attempt
    clock.
    """

    attempt_id: StrictPositiveInt
    session_id: UUID
    source: RecordingSource


class RecordingSourceResult(StrictModel):
    """The independent result of initializing one recording source.

    Fields
    ------
    ``source``
        Which of the two required sources this result describes.

    ``status``
        The source's recording status, typed as the ORM's ``RecordingStatus``. The
        six approved values are the only representable ones, so an unknown status
        cannot enter the contract and no alias can be invented at the boundary.

    ``started_at`` / ``ended_at``
        The recording clock for this source, when it exists. Both must be
        timezone-aware, and ``ended_at`` may not precede ``started_at``, which
        mirrors ``ck_recording_metadata_timestamp_order``. A ``Pending`` source has
        neither.

    ``media_type``
        The media type of the captured stream, when known. It is validated as
        ``type/subtype`` and bounded to the column's 100 characters, so it cannot
        carry a storage path, a bucket URI, or a provider object.

    ``file_size_bytes``
        The captured size, when known. Non-negative, mirroring
        ``ck_recording_metadata_file_size_non_negative``.

    Deliberately absent: ``storage_reference``, any provider or bucket name, any
    credential, any private path, the media bytes, the invitation token, the
    candidate id, ``candidate_code``, and every contact value. ``storage_reference``
    is the private location of a candidate's recording and is the single field
    this boundary exists to keep out. NFR-08 (page 13) keeps the credential out of
    logs, and the PRD leaves the storage provider undecided, so no provider detail
    may be baked into a contract.

    There is no free-text failure message. A failure is expressed by the approved
    ``Failed`` status, which is the vocabulary the Recording Status Contract
    fixes; a free-text reason would be a second, unapproved failure vocabulary and
    a place for internal detail to leak.
    """

    source: RecordingSource
    status: RecordingStatus
    started_at: datetime | None = None
    ended_at: datetime | None = None
    media_type: str | None = None
    file_size_bytes: StrictNonNegativeInt | None = None

    @field_validator("started_at", "ended_at")
    @classmethod
    def timestamps_must_be_timezone_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        """Reject a naive timestamp so an offset is never guessed at the boundary."""

        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Recording timestamps must be timezone-aware")
        return value

    @field_validator("media_type")
    @classmethod
    def media_type_must_be_a_media_type(cls, value: str | None) -> str | None:
        """Refuse anything that is not a bare ``type/subtype`` media type.

        This is the guard that keeps a storage path out of the only free-text
        field in the contract: ``/var/recordings/17/webcam.webm``,
        ``C:\\recordings\\17.webm``, and ``s3://bucket/key`` all fail it.
        """

        if value is None:
            return None
        if len(value) > MAX_MEDIA_TYPE_LENGTH:
            raise ValueError(
                f"media_type must be at most {MAX_MEDIA_TYPE_LENGTH} characters"
            )
        if not _MEDIA_TYPE_PATTERN.fullmatch(value):
            raise ValueError("media_type must be a media type such as video/webm")
        return value

    @model_validator(mode="after")
    def end_must_not_precede_the_start(self) -> "RecordingSourceResult":
        """Refuse an end instant before the start instant.

        This mirrors ``ck_recording_metadata_timestamp_order`` so a result that
        could never be persisted is refused before it is returned. It performs no
        arithmetic and derives no timestamp.
        """

        if (
            self.started_at is not None
            and self.ended_at is not None
            and self.ended_at < self.started_at
        ):
            raise ValueError("ended_at must not precede started_at")
        return self

    @computed_field  # type: ignore[prop-decorator]
    @property
    def outcome(self) -> RecordingInitializationOutcome:
        """The three-way initialization classification, derived from ``status``.

        Derived rather than stored, so the classification and the status cannot
        disagree.
        """

        return RecordingInitializationOutcome.from_recording_status(self.status)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_ready(self) -> bool:
        """Whether this source is ready for assessment startup.

        Only a persisted ``Recording`` status is ready. ``Completed`` is not ready
        because a source that has already finished is not capturing, and
        ``Interrupted`` is not ready because it has to return to ``Recording``
        first. This is the per-source half of Issue #112's readiness gate.
        """

        return self.status is RecordingStatus.RECORDING


class RecordingSessionResponse(StrictModel):
    """The logical recording session of one attempt, with both required sources.

    Fields
    ------
    ``session_id``
        The logical correlation identifier supplied to initialization. It is not
        persisted and is not a foreign key; see the module docstring.

    ``attempt_id``
        The attempt both sources belong to. One attempt has at most one recording
        row per source (``uq_recording_metadata_attempt_source``), so both entries
        describe the same attempt.

    ``sources``
        Exactly two entries, one per required source, in no required order. A
        session with a missing source, a duplicated source, or any third source is
        refused at construction, so the response cannot describe a half-known
        session.

    Readiness is derived, never asserted:

    ``ready``
        True only when *both* sources are persisted as ``Recording``. FR-14
        (page 7) makes camera and screen sharing jointly necessary, so a session
        with one ``Recording`` source is not ready. This is the same conclusion
        Issue #112's ``StartupInput.all_sources_ready`` reaches, and the two are
        proven to agree for every status in the test module.

    ``partially_initialized``
        True when exactly one source is ready and the other is not. That is the
        explicit partial state Issue #113 requires: one source succeeded and the
        other did not, and the session must not be presented as complete. A
        session where neither source is ready is not partial — it is simply not
        initialized.

    ``failed_sources`` / ``not_ready_sources``
        Which sources are in the terminal ``Failed`` status, and which are not
        ready, in the approved source order so two callers never disagree.

    Deliberately absent: every field the per-source result excludes, plus any
    aggregate storage location. The session adds no information about the
    candidate, the invitation, or the exam beyond the attempt id.

    This response is internal. It is consumed by the startup orchestration
    (Issue #120) and is not a candidate-facing payload; the candidate-facing start
    exchange remains Issue #109's contract, which models only its two successful
    outcomes and leaves every refusal to the transport layer's single generic
    error (section 9, page 12).
    """

    session_id: UUID
    attempt_id: StrictPositiveInt
    sources: tuple[RecordingSourceResult, ...]

    @field_validator("sources")
    @classmethod
    def sources_are_exactly_the_required_ones(
        cls, value: tuple[RecordingSourceResult, ...]
    ) -> tuple[RecordingSourceResult, ...]:
        """Refuse a missing, duplicated, or unsupported source.

        Both required sources must be represented exactly once. A duplicate is
        refused rather than merged, because two results for one source would make
        the session's status ambiguous and the readiness conclusion unsound.
        """

        seen = [result.source for result in value]
        if len(set(seen)) != len(seen):
            raise ValueError("A recording session must not repeat a source")
        missing = [
            source.value
            for source in RECORDING_SOURCES
            if source not in set(seen)
        ]
        if missing:
            raise ValueError(
                "A recording session must represent every required source; "
                f"missing: {', '.join(missing)}"
            )
        return value

    def _for(self, source: RecordingSource) -> RecordingSourceResult:
        """Return the result for one source, which validation guarantees exists."""

        for result in self.sources:
            if result.source is source:
                return result
        raise ValueError(f"No result for source: {source.value}")

    @computed_field  # type: ignore[prop-decorator]
    @property
    def webcam(self) -> RecordingSourceResult:
        """The webcam result, addressed by name."""

        return self._for(RecordingSource.WEBCAM)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def screen(self) -> RecordingSourceResult:
        """The screen result, addressed by name."""

        return self._for(RecordingSource.SCREEN)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def ready(self) -> bool:
        """Whether the whole session is ready, which requires both sources.

        Never true when only one source is ``Recording``: FR-14 (page 7) makes
        both necessary, and reporting a one-source session as ready would let the
        startup gate pass on a session the PRD calls impossible.
        """

        return all(result.is_ready for result in self.sources)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def partially_initialized(self) -> bool:
        """Whether exactly one source is ready and the other is not.

        This is the explicit partial state: one source succeeded, the other did
        not, and the session is not complete. It is never true together with
        ``ready``.
        """

        ready_count = sum(1 for result in self.sources if result.is_ready)
        return ready_count == 1

    @computed_field  # type: ignore[prop-decorator]
    @property
    def failed_sources(self) -> tuple[str, ...]:
        """The sources in the terminal ``Failed`` status, in the approved order."""

        return tuple(
            source.value
            for source in RECORDING_SOURCES
            if self._for(source).status is RecordingStatus.FAILED
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def not_ready_sources(self) -> tuple[str, ...]:
        """The sources that are not ready, in the approved order.

        Ordered by ``RECORDING_SOURCES`` rather than by the order the caller
        supplied, so the value is stable and comparable with Issue #112's
        ``StartupInput.not_ready_sources``.
        """

        return tuple(
            source.value
            for source in RECORDING_SOURCES
            if not self._for(source).is_ready
        )
