"""Issue #145: candidate assessment re-entry API contract.

What this boundary is for
-------------------------
A candidate's browser reloads, crashes, or loses its network mid-assessment and
comes back. This contract is what the re-entry endpoint answers with: the state
of the attempt they already have, the question they were on, and whether the
Backend currently permits them to touch it.

The invitation token is the only credential. ``session_id`` is the browser
session ownership key Issue #144 established, not a second credential: the
Backend stores only its SHA-256 digest and compares against that. No attempt id,
candidate id, position, deadline, or status is accepted from the client, so
there is no field through which a candidate could steer the response.

Why the question is returned while interaction is blocked
---------------------------------------------------------
The PRD requires the persisted question and saved answer to be shown immediately
on re-entry, including while the attempt is paused for a recording interruption.
Showing it is not permission to use it. ``interaction_permitted`` is the single
field that says whether answer changes, navigation, and completion are allowed,
and it is a computed field: it is derived from the Backend's own recording state
and cannot be set by a client, because ``StrictModel`` forbids unknown fields and
a computed field is never read from input.

Why connectivity is a separate object
-------------------------------------
An Internet outage and a webcam or screen interruption are different events with
different consequences. A recording interruption pauses the attempt and consumes
the recovery budget; an Internet outage does neither, and must never extend the
deadline. They are therefore two fields, never one flag, so a client cannot read
connectivity loss as a recording pause or the reverse.

Deliberately absent: the raw invitation token, the session owner hash, the
attempt id, the candidate id, the exam id, the invitation id, scores, correctness
flags, answer keys, and any HR metadata. The attempt id in particular is absent
even though it is the row this endpoint reads, because the client never needs it
and returning it would hand out an identifier the contract does not accept.
"""

from datetime import datetime
from enum import Enum
from typing import Annotated
from uuid import UUID

from pydantic import Field, SkipValidation, StrictInt, computed_field, field_validator

from app.models.assessment_attempt import AttemptStatus
from app.schemas.base import StrictModel
from app.schemas.candidate_question import CandidateQuestion
from app.schemas.recording_session import (
    RECORDING_SOURCES,
    RecordingSource,
    RecordingSourceResult,
)

# The same token shape the recording-session contract accepts. Kept as local
# constants rather than imported from that module so this contract states its own
# bounds; the two are deliberately equal because they authenticate the same
# credential.
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)

StrictNonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class CandidateReentryInputError(ValueError):
    """A fixed, non-sensitive request error."""


class CandidateReentryOutcome(str, Enum):
    """Backend decisions for initial entry, re-entry, and terminal/active states.

    ``RESUMED`` is the only outcome that carries question content. ``INITIAL``
    starts the first-entry flow, ``SESSION_ACTIVE`` blocks a second browser, and
    ``TERMINAL`` carries no question, answer, or interaction permission.

    ``outcome`` is authoritative. It is the field that decides re-entry
    eligibility and, through ``interaction_permitted``, whether the candidate may
    act at all. ``status`` is descriptive: it reports what the attempt row
    currently holds, which can lag behind the Backend's decision. The two are
    therefore allowed to disagree, and when they do, ``outcome`` is what a client
    must follow.

    Every other reason a re-entry cannot proceed (an invalid token, a passed
    deadline, another browser holding the attempt) is an HTTP refusal rather than
    an outcome, because in each of those cases there is no attempt state this
    endpoint is entitled to describe.
    """

    RESUMED = "Resumed"
    TERMINAL = "Terminal"
    INITIAL = "Initial"
    SESSION_ACTIVE = "Session Active"


class CandidateReentryRequest(StrictModel):
    """The invitation token plus the browser session id that owns the attempt.

    ``session_id`` is typed as a UUID so its shape is enforced at the boundary.
    The Backend hashes it and compares the digest to the persisted owner. The
    generation is a fencing token and does not replace the session id.

    Unknown fields remain rejected by ``StrictModel``, so a smuggled
    ``attempt_id``, ``position``, ``deadline_at``, ``status``, ``active_session_id_hash``,
    or ``is_owner`` cannot enter through this contract.
    """

    token: Annotated[str, SkipValidation]
    session_id: UUID
    session_generation: Annotated[StrictInt, Field(ge=1)]

    def __repr_args__(self):
        """Never render the token, so it cannot reach a log through a repr."""

        for name, value in super().__repr_args__():
            if name != "token":
                yield name, value


def validate_candidate_reentry_request(request: CandidateReentryRequest) -> str:
    """Validate the bearer token and return it for hashing.

    The token is checked here rather than in the field validator so the refusal
    is the route's own fixed input error, and so this function is the one place
    the accepted shape is stated. A rejected token carries no echo of its value.
    """

    token = request.token
    if (
        not isinstance(token, str)
        or not MIN_TOKEN_LENGTH <= len(token) <= MAX_TOKEN_LENGTH
        or not _TOKEN_ALPHABET.issuperset(token)
    ):
        raise CandidateReentryInputError("Invalid re-entry request")

    return token


class ConnectivitySource(str, Enum):
    """The connectivity signals, which are not recording sources.

    Internet is deliberately its own enum rather than a member of
    ``RecordingSource``. The recording contract admits exactly webcam and screen,
    and connectivity is not a recording source: it does not pause the attempt,
    consume the recovery budget, or extend the deadline. Giving it a separate type
    means a connectivity value cannot be passed where a recording source is
    expected, so the two cannot be conflated by accident.
    """

    INTERNET = "internet"


class CandidateReentryRecordingState(StrictModel):
    """Backend-authoritative recording readiness and recovery state.

    ``paused`` and ``open_sources`` come from the interruption service's own
    persisted view, so they describe recording outages only. ``recovered`` is the
    explicit confirmation the PRD requires before interaction is allowed; it is
    computed from ``paused`` so the two can never disagree.

    ``recovery_deadline_at`` and ``remaining_seconds`` are the recovery window of
    the currently open pause, measured from the server interruption event against
    the attempt-wide 120-second budget. Both are ``None``/``0`` when nothing is
    open. This is a per-pause recovery window, not an attempt-wide cumulative
    paused duration, and it is not the assessment deadline.

    ``webcam_ready`` and ``screen_ready`` describe whether each required source
    is actively recording. A source that has never been initialized is not ready.
    """

    paused: bool
    open_sources: tuple[RecordingSource, ...]
    recovery_deadline_at: datetime | None = None
    remaining_seconds: StrictNonNegativeInt = 0
    sources: tuple[RecordingSourceResult, ...] = ()
    webcam_ready: bool = False
    screen_ready: bool = False

    @field_validator("recovery_deadline_at")
    @classmethod
    def recovery_deadline_must_be_timezone_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Recovery deadline must be timezone-aware")
        return value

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

    @computed_field
    @property
    def recovered(self) -> bool:
        """Whether the Backend confirms every recording source is back.

        The inverse of ``paused``, stated as its own field because it is the
        condition the interaction gate is written against and naming it makes the
        gate readable. Deriving it rather than storing it is what keeps the two
        from ever contradicting each other.
        """

        return not self.paused

    @computed_field
    @property
    def all_sources_ready(self) -> bool:
        """Whether both required sources are actively recording."""

        return self.webcam_ready and self.screen_ready


class CandidateReentryConnectivityState(StrictModel):
    """Internet connectivity, reported strictly apart from recording state.

    ``internet_available`` is derived from the persisted network events, so it
    reflects the last connectivity fact the Backend actually recorded. It is
    informational: an Internet outage does not pause the attempt, does not consume
    the recording recovery budget, and does not extend the deadline. A candidate
    whose connection is down simply cannot deliver a request; that is a transport
    fact, not an assessment state.
    """

    internet_available: bool
    open_sources: tuple[ConnectivitySource, ...] = ()


class CandidateReentryResponse(StrictModel):
    """The state of an existing attempt, as the Backend currently holds it.

    ``outcome`` is the authoritative field: it decides whether the attempt is
    re-enterable and, through ``interaction_permitted``, whether the candidate may
    act. ``status`` is the persisted attempt status, reported for display. It is
    not a permission and it can lag behind ``outcome``: an attempt whose recording
    interruption has already exceeded the 120-second budget is answered as
    ``TERMINAL`` while its row still reads ``In Progress``, because the
    ``In Progress`` -> ``Interrupted`` transition belongs to the expired-
    interruption worker and this endpoint never performs it. A client must
    therefore gate on ``outcome`` and must never read ``status = In Progress`` as
    permission to resume when ``outcome = Terminal``. ``deadline_at`` is the
    attempt's authoritative deadline; ``remaining_seconds`` is derived from that
    deadline and the server clock, never from a client value. A re-entry never
    resets the timer, the question position, or any answer, so these are the same
    values the candidate had before they disconnected.

    ``current_question`` carries the persisted question at the persisted position
    together with the candidate's own saved selection. It is absent for a terminal
    attempt, and present during a recoverable recording pause because the
    candidate is entitled to see where they were even while they may not act on
    it.

    ``interaction_permitted`` is the single authorization flag. It is true only
    when ``outcome`` is ``RESUMED``, both recording sources are actively
    recording, and the Backend confirms recovery. It reads ``outcome`` and never
    ``status``, so a stale ``In Progress`` row on an over-budget attempt cannot
    open the gate. Question visibility never implies it.
    """

    outcome: CandidateReentryOutcome
    status: AttemptStatus
    session_generation: int | None = None
    deadline_at: datetime | None = None
    remaining_seconds: StrictNonNegativeInt = 0
    current_question: CandidateQuestion | None = None
    recording: CandidateReentryRecordingState | None = None
    connectivity: CandidateReentryConnectivityState | None = None

    @field_validator("deadline_at")
    @classmethod
    def deadline_must_be_timezone_aware(
        cls, value: datetime | None
    ) -> datetime | None:
        if value is not None and (value.tzinfo is None or value.utcoffset() is None):
            raise ValueError("Assessment deadline must be timezone-aware")
        return value

    @computed_field
    @property
    def interaction_permitted(self) -> bool:
        """Whether the candidate may change answers, navigate, or submit now.

        Every clause is a Backend fact. The attempt must be resumable, both
        required recording sources must be actively recording, and the interruption
        service must confirm recovery. A terminal attempt fails the first clause, a
        paused attempt fails the third, and an attempt whose sources were never
        initialized fails the second, so none of them can reach ``True`` by
        accident.
        """

        return (
            self.outcome is CandidateReentryOutcome.RESUMED
            and self.recording is not None
            and self.recording.recovered
            and self.recording.all_sources_ready
        )
