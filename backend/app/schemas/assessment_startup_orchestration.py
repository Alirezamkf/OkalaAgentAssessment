"""Issue #112: internal contract for coordinating assessment startup.

Scope
-----
This module defines the *shape* of the startup orchestration exchange and the
approved recording readiness rules. It implements no orchestration: it opens no
transaction, takes no lock, writes no row, transitions no attempt, initializes no
recording, and retrieves no question. Issue #120 owns the orchestration service.

The approved PRD governs this contract:

* Section 5.2 (page 4), step 5: the candidate is granted camera and screen
  sharing, and step 6: "with the start of the server timer, both recordings and
  the first question become active together". Startup is therefore one
  coordinated activation, not a sequence of independent successes.
* Section 5.2 (page 4), step 4: consent is given once, before recording starts,
  and the attempt stays ``Not Started`` while recording is stopped.
* Section 5.3 (page 5): ``Not Started`` becomes ``In Progress`` only inside the
  link window; the per-attempt server deadline is authoritative even when the
  link window closes earlier; the initial deadline is the server start time plus
  the exam duration; re-entry before the deadline does not reset the remaining
  time.
* Section 6.2 (page 5): ``In Progress`` means the attempt has started and the
  deadline has not expired.
* FR-04 (page 6) and FR-08 (page 7): the duration is 25 minutes by default and
  may only be changed within 20 to 25 minutes, before publication.
* FR-13 (page 7): until a successful transition to ``In Progress``, no question,
  option, question image, or answer key is sent to the candidate's browser.
* FR-14 (page 7): without working camera and screen sharing the start is not
  possible; the candidate sees an understandable message and the failure is
  recorded. Microphone is not requested.
* FR-16 (page 8): if camera or screen sharing is not established, the Start
  button is inactive and the earlier steps do not count as completed.
* FR-23 (page 8): a screen-share or camera stop longer than 120 seconds marks the
  attempt ``Interrupted`` with incomplete recording; a gap of 120 seconds or less
  is recorded and added to the deadline.
* Section 8 (page 11): the approved event types this contract may reference are
  ``CameraStopped``, ``ScreenShareStopped``, ``RecordingGap``, ``Reentered``, and
  ``ConcurrentSessionBlocked``.
* Section 9 (page 12): an invalid link produces one uniform message; a start
  without camera or screen sharing is announced as impossible; a concurrent
  second session is not allowed.
* DD-05 (page 16): only entering through the exam link starts an attempt, and the
  start is server-timed.
* DD-25 (page 17): the server clock is the reference for the deadline.
* NFR-08 (page 13): the full link token never reaches support logs.
* NFR-10 (page 13): English status names live in data and reports only.

Why this module is not a public API contract
--------------------------------------------
Every type here is internal to the Backend. The candidate-facing start exchange
is Issue #109's ``CandidateAssessmentStartRequest`` / ``CandidateAssessmentStartResponse``,
and Issue #109 already decided, for PRD reasons, that the start operation models
only its two successful outcomes and leaves every refusal to the transport
layer's single generic error. Section 9 (page 12) and FR-12 (page 7) forbid a
refusal that reveals which prerequisite failed.

The outcomes below are therefore deliberately *distinguishable* and deliberately
*internal*: the orchestration service needs to know whether the webcam, the
screen, or both failed so it can record the right event and release the right
resources, but that distinction must never be serialized to the candidate. The
mapping from an internal outcome to the public response is stated in the contract
document (``docs/architecture/assessment-startup-orchestration-contract.md``) and
is Issue #120's job, not this module's.

Why recording readiness is a rule and not a schema field
--------------------------------------------------------
Issue #113 defines the recording session schemas. This module must not duplicate
them, so it does not model a recording session. It models only the readiness
*conclusion* the orchestration needs: which of the two required sources is
persisted as ``Recording``. The source values and the six statuses are read from
the existing ORM model rather than restated, so the two cannot drift.
"""

from datetime import datetime, timedelta
from enum import Enum
from typing import Annotated

from pydantic import Field, StrictInt, field_validator, model_validator

from app.models.assessment_attempt import AttemptStatus
from app.models.recording_metadata import RecordingStatus
from app.schemas.base import StrictModel

# The two recording sources required for a successful startup, in the approved
# order. They are the only values ``ck_recording_metadata_source_allowed``
# permits, and the PRD requests no microphone (FR-14, page 7; DD-08, page 16).
#
# The tuple is derived from the database constraint rather than invented here: a
# third source would have to be added to the migration first.
REQUIRED_RECORDING_SOURCES: tuple[str, str] = ("webcam", "screen")

# A real positive integer, with no coercion. ``PositiveInt`` would accept ``True``
# as ``1`` and ``"17"`` as ``17``, so a boolean or a string could stand in for a
# database identifier. This mirrors ``StrictPositiveInt`` in
# ``candidate_assessment_start`` and ``exam_template_question_update``.
StrictPositiveInt = Annotated[StrictInt, Field(gt=0)]

# The approved exam duration bounds (FR-04 page 6, FR-08 page 7, DD-01 page 15).
# The database enforces the same range in ``ck_exams_duration_minutes_range``.
MIN_EXAM_DURATION_MINUTES = 20
MAX_EXAM_DURATION_MINUTES = 25
DEFAULT_EXAM_DURATION_MINUTES = 25

# The PRD's recording-gap tolerance (FR-23 page 8, DD-09 page 16): a stop of 120
# seconds or less is recorded and added back to the deadline; a longer stop
# interrupts the attempt.
RECORDING_GAP_TOLERANCE_SECONDS = 120


class StartupSourceReadiness(str, Enum):
    """Whether one required recording source is ready for activation.

    ``RECORDING`` is the only value that permits startup, and it means the
    source's ``RecordingMetadata.status`` is persisted as ``Recording``. Every
    other value is not ready, including ``INTERRUPTED``: an interrupted source has
    to return to ``Recording`` before startup may proceed, and ``COMPLETED`` is
    not ready either, because a source that has already finished is not capturing.

    ``MISSING`` is distinct from ``PENDING`` on purpose. ``PENDING`` means a
    metadata row exists and capture has not started; ``MISSING`` means there is
    no row at all. Both block startup, but only ``MISSING`` tells the
    orchestration that initialization has to create the row rather than advance
    it, which is the difference between Issue #113's initialization operation and
    a transition on an existing row.
    """

    MISSING = "Missing"
    PENDING = "Pending"
    STARTING = "Starting"
    RECORDING = "Recording"
    INTERRUPTED = "Interrupted"
    FAILED = "Failed"
    COMPLETED = "Completed"

    @property
    def is_ready(self) -> bool:
        """Only a source persisted as ``Recording`` is ready."""

        return self is StartupSourceReadiness.RECORDING

    @classmethod
    def from_recording_status(
        cls, status: RecordingStatus | None
    ) -> "StartupSourceReadiness":
        """Map a persisted recording status, or its absence, to readiness.

        ``None`` means no ``RecordingMetadata`` row exists for the source. The
        six real values map one to one, so this cannot silently invent a state.
        """

        if status is None:
            return cls.MISSING
        return cls(status.value)


class StartupPrerequisite(str, Enum):
    """A startup precondition outside recording that was not satisfied.

    These are internal diagnostics, not a public refusal vocabulary. Each value
    names the check that failed so the orchestration can record the correct event
    and log line; the candidate sees one uniform message.

    The vocabulary is deliberately coarse where Issue #85 already owns the finer
    distinction. ``INVITATION_NOT_USABLE`` covers a cancelled exam, a cancelled
    invitation, a link window that has not opened, an expired link, and an active
    identity lockout, because the orchestration receives one resolved usability
    flag; the specific reason is available from Issue #85's
    ``InvitationValidationOutcome`` and is not re-modelled here.
    """

    EXAM_NOT_PUBLISHED = "Exam Not Published"
    INVITATION_NOT_USABLE = "Invitation Not Usable"
    IDENTITY_NOT_VERIFIED = "Identity Not Verified"
    CONSENT_NOT_ACCEPTED = "Consent Not Accepted"


class StartupOutcome(str, Enum):
    """The internal result of one startup attempt.

    ``STARTED``
        Both sources reached ``Recording`` and the attempt moved to
        ``In Progress`` with server-produced ``started_at`` and ``deadline_at``.

    ``RESUMED``
        The attempt was already ``In Progress``. That is the whole meaning of
        this outcome. Re-entry never resets the deadline (section 5.3, page 5),
        so the existing clock is returned unchanged.

        ``RESUMED`` asserts nothing beyond the attempt's current status. In
        particular it does **not** mean any of the following, and no docstring,
        caller, or later implementation may read it as if it did:

        * **It does not prove the deadline is still valid.** ``RESUMED`` is
          returned before any time comparison, because
          ``derive_startup_outcome`` takes no clock and performs none. An
          ``In Progress`` attempt whose deadline has already expired still
          derives ``RESUMED``. Deadline eligibility is the invitation validation
          service's decision, not this contract's, and a caller that treated
          ``RESUMED`` as "resumable right now" without that check would be wrong.
        * **It does not mean the initial-startup readiness gate was
          re-evaluated.** Recording readiness is checked only on the
          ``Not Started`` path. A re-entering candidate whose webcam is now
          ``Interrupted`` or ``Failed`` still derives ``RESUMED``; the readiness
          of the sources is not consulted at all for an ``In Progress`` attempt.
          Whether re-entry should re-gate on recording is an open product
          decision recorded in the contract document, not a rule this outcome
          enforces.

    ``WEBCAM_NOT_READY`` / ``SCREEN_NOT_READY``
        Exactly one required source is not persisted as ``Recording`` and the
        other is. This is a partial initialization and is never a successful
        start.

    ``RECORDING_NOT_READY``
        Both required sources are not ready. Reported separately from the
        single-source cases because the recovery work differs: two sources need
        initialization rather than one.

    ``PREREQUISITE_NOT_MET``
        A precondition outside recording failed. ``prerequisite`` names it.

    ``NOT_STARTABLE``
        The attempt already has a terminal status: ``Submitted``, ``Timed Out``,
        ``Interrupted``, or ``Cancelled``. These are the only statuses for which
        ``derive_startup_outcome`` returns ``NOT_STARTABLE``.

    Only ``STARTED`` and ``RESUMED`` describe an ``In Progress`` attempt. Every
    other outcome is an initial-startup failure and therefore describes an
    attempt that is still ``Not Started``; ``StartupResult`` enforces that.

    The partial cases exist because FR-14 (page 7) and FR-16 (page 8) make a
    start without both sources impossible, and because the orchestration has to
    release the source that did initialize. Collapsing them into one failure
    would leave the caller unable to tell a webcam problem from a screen problem,
    which is exactly the distinction the candidate-facing message must not reveal
    but the backend must still know.
    """

    STARTED = "Started"
    RESUMED = "Resumed"
    WEBCAM_NOT_READY = "Webcam Not Ready"
    SCREEN_NOT_READY = "Screen Not Ready"
    RECORDING_NOT_READY = "Recording Not Ready"
    PREREQUISITE_NOT_MET = "Prerequisite Not Met"
    NOT_STARTABLE = "Not Startable"

    @property
    def is_success(self) -> bool:
        """Only a fully activated or resumed attempt is a successful startup."""

        return self in (StartupOutcome.STARTED, StartupOutcome.RESUMED)


class StartupInput(StrictModel):
    """Everything the orchestration is allowed to receive.

    Fields
    ------
    ``attempt_id``
        The prepared attempt from Issue #110. It is the only identifier the
        orchestration accepts, and it is the attempt's own id: the invitation,
        candidate, and exam are resolved from it by backend services, never
        supplied by the caller.

    ``webcam_readiness`` / ``screen_readiness``
        The readiness the backend concluded for each required source. These are
        *conclusions*, not client claims: the orchestration service derives them
        from persisted ``RecordingMetadata`` rows, and this contract carries them
        so the decision is explicit and testable rather than implied by a query.

    Deliberately absent: the invitation token or its digest, the candidate id,
    ``candidate_code``, the exam id, any client-supplied timestamp, any
    client-asserted readiness flag, and any storage reference. FR-16 (page 8)
    makes readiness a server-side conclusion, and NFR-08 (page 13) keeps the
    credential out of everything that could be logged. A client that could assert
    its own readiness would replace the backend's checks with its own claim.
    """

    attempt_id: StrictPositiveInt
    webcam_readiness: StartupSourceReadiness
    screen_readiness: StartupSourceReadiness

    @property
    def ready_sources(self) -> tuple[str, ...]:
        """The required sources that are persisted as ``Recording``."""

        readiness = {
            "webcam": self.webcam_readiness,
            "screen": self.screen_readiness,
        }
        return tuple(
            source
            for source in REQUIRED_RECORDING_SOURCES
            if readiness[source].is_ready
        )

    @property
    def not_ready_sources(self) -> tuple[str, ...]:
        """The required sources that are not ready, in the approved order."""

        readiness = {
            "webcam": self.webcam_readiness,
            "screen": self.screen_readiness,
        }
        return tuple(
            source
            for source in REQUIRED_RECORDING_SOURCES
            if not readiness[source].is_ready
        )

    @property
    def all_sources_ready(self) -> bool:
        """Whether both required sources are ready, which is the startup gate."""

        return not self.not_ready_sources


class StartupContext(StrictModel):
    """The resolved invitation and exam context, supplied by backend services.

    The orchestration never looks these up itself; it receives them from the
    services that already own invitation resolution (Issue #85) and attempt
    preparation (Issue #110). Carrying them explicitly keeps the orchestration
    free of its own lookup rules and makes the deadline derivation checkable.

    ``exam_duration_minutes`` is the configured duration the deadline is derived
    from. It is validated against the approved 20 to 25 minute range here because
    the database constraint ``ck_exams_duration_minutes_range`` already makes any
    other value unrepresentable, so a context carrying one would describe an exam
    that cannot exist. Validating at construction is what lets the derivation
    functions below treat the duration as trustworthy.
    """

    exam_id: StrictPositiveInt
    exam_duration_minutes: StrictInt
    exam_published: bool
    invitation_usable: bool
    identity_verified: bool
    consent_accepted: bool

    @field_validator("exam_duration_minutes")
    @classmethod
    def duration_within_the_approved_range(cls, value: int) -> int:
        """Refuse a duration the PRD does not allow (FR-04, FR-08)."""

        if not MIN_EXAM_DURATION_MINUTES <= value <= MAX_EXAM_DURATION_MINUTES:
            raise ValueError(
                "Exam duration must be between "
                f"{MIN_EXAM_DURATION_MINUTES} and {MAX_EXAM_DURATION_MINUTES} minutes"
            )
        return value


class StartupResult(StrictModel):
    """The internal result of one startup attempt.

    Fields
    ------
    ``outcome``
        Which startup result occurred. Only ``STARTED`` and ``RESUMED`` are
        successful.

    ``attempt_id``
        The attempt the result refers to. It is present for every outcome,
        including failures, so the caller can address the attempt it asked about
        without a second lookup.

    ``status``
        The attempt's status after the operation. It is ``In Progress`` for a
        successful startup. Initial prerequisite and recording failures preserve
        ``Not Started`; ``NOT_STARTABLE`` preserves the existing terminal
        status (``Submitted``, ``Timed Out``, ``Interrupted``, or
        ``Cancelled``) that made startup impossible. Typed as
        ``AttemptStatus`` because the result reports the attempt's actual
        lifecycle state rather than replacing it with a generic failure state.

    ``started_at`` / ``deadline_at``
        The server-produced clock. Both are present for ``STARTED`` and
        ``RESUMED``, and both are absent for every failure, because a failed
        startup has no clock. They are never derived from a client value
        (FR-17 page 8, DD-25 page 17).

    ``prerequisite``
        Which precondition failed, for ``PREREQUISITE_NOT_MET`` only. It is the
        internal diagnostic; it is not the candidate-facing message.

    ``not_ready_sources``
        The required sources that were not persisted as ``Recording``, for the
        partial and not-ready outcomes. Empty for a successful startup.

    ``first_question_available``
        Whether the first question may be delivered. It is ``True`` only for a
        successful startup, which is how FR-13 (page 7) is expressed in the
        contract: no question before a valid transition to ``In Progress``.

    Deliberately absent: the invitation token or digest, the candidate id,
    ``candidate_code``, contact values, the storage reference, the media type,
    any provider or bucket name, the question text, and every score. NFR-08
    (page 13) keeps the credential out of logs, and FR-13 (page 7) keeps the
    question out of everything before a successful start.
    """

    outcome: StartupOutcome
    attempt_id: StrictPositiveInt
    status: AttemptStatus
    started_at: datetime | None = None
    deadline_at: datetime | None = None
    prerequisite: StartupPrerequisite | None = None
    not_ready_sources: tuple[str, ...] = ()
    first_question_available: bool = False

    @field_validator("started_at", "deadline_at")
    @classmethod
    def timestamps_must_be_timezone_aware(cls, value: datetime | None) -> datetime | None:
        """Reject a naive timestamp so an offset is never guessed at the boundary."""

        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Startup timestamps must be timezone-aware")
        return value

    @field_validator("not_ready_sources")
    @classmethod
    def sources_are_the_approved_ones(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Refuse an unknown source name and refuse duplicates.

        The two required sources are the only permitted values, so a
        ``microphone`` entry cannot be represented at all.
        """

        unknown = [
            source for source in value if source not in REQUIRED_RECORDING_SOURCES
        ]
        if unknown:
            raise ValueError(f"Unknown recording source: {unknown[0]}")
        if len(set(value)) != len(value):
            raise ValueError("Recording sources must not repeat")
        return value

    @model_validator(mode="after")
    def outcome_must_be_consistent_with_the_rest(self) -> "StartupResult":
        """Enforce the invariants that tie the outcome to the other fields.

        These are contract invariants, not orchestration logic: they state what a
        coherent result looks like so a caller cannot construct a result that
        claims success without a clock, or a failure that leaves the attempt
        running. The checks perform no arithmetic and derive no deadline.
        """

        if self.outcome.is_success:
            if self.status is not AttemptStatus.IN_PROGRESS:
                raise ValueError("A successful startup must report In Progress")
            if self.started_at is None or self.deadline_at is None:
                raise ValueError("A successful startup must carry both timestamps")
            if self.deadline_at <= self.started_at:
                raise ValueError("deadline_at must be after started_at")
            if self.not_ready_sources:
                raise ValueError("A successful startup has no unready sources")
            if self.prerequisite is not None:
                raise ValueError("A successful startup has no unmet prerequisite")
            if not self.first_question_available:
                raise ValueError(
                    "A successful startup makes the first question available"
                )
            return self

        # Every failure has no clock and releases no question. Initial
        # prerequisite/recording failures leave the attempt Not Started.
        # Not Startable is different: it preserves the terminal status that
        # caused startup to be impossible.
        if self.outcome is StartupOutcome.NOT_STARTABLE:
            terminal_statuses = (
                AttemptStatus.SUBMITTED,
                AttemptStatus.TIMED_OUT,
                AttemptStatus.INTERRUPTED,
                AttemptStatus.CANCELLED,
            )
            if self.status not in terminal_statuses:
                raise ValueError(
                    "Not Startable must preserve a terminal attempt status"
                )
        elif self.status is not AttemptStatus.NOT_STARTED:
            raise ValueError(
                "An initial startup failure must report Not Started, "
                f"not {self.status.value}"
            )
        if self.started_at is not None or self.deadline_at is not None:
            raise ValueError("A failed startup must not carry a clock")
        if self.first_question_available:
            raise ValueError("A failed startup must not release the first question")

        if self.outcome is StartupOutcome.PREREQUISITE_NOT_MET:
            if self.prerequisite is None:
                raise ValueError("A prerequisite failure must name the prerequisite")
        elif self.prerequisite is not None:
            raise ValueError("Only a prerequisite failure names a prerequisite")

        if self.outcome in (
            StartupOutcome.WEBCAM_NOT_READY,
            StartupOutcome.SCREEN_NOT_READY,
        ):
            if len(self.not_ready_sources) != 1:
                raise ValueError("A single-source failure names exactly one source")
            expected = (
                "webcam"
                if self.outcome is StartupOutcome.WEBCAM_NOT_READY
                else "screen"
            )
            if self.not_ready_sources[0] != expected:
                raise ValueError("The unready source must match the outcome")
        elif self.outcome is StartupOutcome.RECORDING_NOT_READY:
            if set(self.not_ready_sources) != set(REQUIRED_RECORDING_SOURCES):
                raise ValueError("Both required sources must be unready")
        elif self.not_ready_sources:
            raise ValueError("This outcome does not report unready sources")

        return self


def derive_startup_prerequisite(
    context: StartupContext,
) -> StartupPrerequisite | None:
    """Name the first unmet non-recording prerequisite, or ``None``.

    The order is the contract's sequencing: the exam has to be published, then
    the invitation has to be usable, then identity, then consent. Section 5.2
    (page 4) fixes that order for the candidate flow, and reporting a later
    failure while an earlier one holds would misdescribe what the candidate has
    to do next.

    The exam duration is not checked here because ``StartupContext`` already
    refuses a duration outside the approved range at construction.
    """

    if not context.exam_published:
        return StartupPrerequisite.EXAM_NOT_PUBLISHED
    if not context.invitation_usable:
        return StartupPrerequisite.INVITATION_NOT_USABLE
    if not context.identity_verified:
        return StartupPrerequisite.IDENTITY_NOT_VERIFIED
    if not context.consent_accepted:
        return StartupPrerequisite.CONSENT_NOT_ACCEPTED
    return None


def derive_startup_outcome(
    startup_input: StartupInput,
    context: StartupContext,
    *,
    attempt_status: AttemptStatus,
) -> StartupOutcome:
    """Derive the outcome of a startup attempt from its inputs.

    The order of the checks is the contract's sequencing: the attempt must be
    startable at all, then the non-recording prerequisites, then recording
    readiness. Recording is checked last because it is the only prerequisite the
    candidate can still fix by granting permission, and reporting a recording
    failure for an attempt that could never have started would be misleading.

    An ``In Progress`` attempt short-circuits to ``RESUMED`` before any other
    check runs. That is deliberate: ``RESUMED`` means only "the attempt is
    already ``In Progress``". It does not prove the deadline is still valid, and
    it does not mean the initial-startup recording readiness gate was
    re-evaluated, because neither the clock nor the source readiness is consulted
    on that path. Deadline eligibility belongs to the invitation validation
    service.

    This function decides an outcome and nothing else. It does not read the
    database, take a lock, write a row, or transition the attempt; Issue #120
    owns those. It exists so the outcome vocabulary is testable without a
    database, which is the only kind of test this contract issue may add.

    Returns:
        The outcome. ``STARTED`` requires every prerequisite to hold and both
        sources to be ready. ``RESUMED`` requires only that the attempt is
        already ``In Progress``.
    """

    if attempt_status is AttemptStatus.IN_PROGRESS:
        return StartupOutcome.RESUMED
    if attempt_status is not AttemptStatus.NOT_STARTED:
        return StartupOutcome.NOT_STARTABLE

    if derive_startup_prerequisite(context) is not None:
        return StartupOutcome.PREREQUISITE_NOT_MET

    not_ready = startup_input.not_ready_sources
    if not not_ready:
        return StartupOutcome.STARTED
    if len(not_ready) == len(REQUIRED_RECORDING_SOURCES):
        return StartupOutcome.RECORDING_NOT_READY
    return (
        StartupOutcome.WEBCAM_NOT_READY
        if not_ready[0] == "webcam"
        else StartupOutcome.SCREEN_NOT_READY
    )


def derive_deadline(started_at: datetime, exam_duration_minutes: int) -> datetime:
    """Derive the server deadline from the server start instant and the duration.

    Section 5.3 (page 5) fixes the deadline as the server start time plus the exam
    duration, and DD-25 (page 17) makes the server clock the reference. This is
    the one arithmetic rule the contract states; it is a pure function so the
    later implementation cannot quietly substitute a client timestamp or a
    different rounding.

    The start instant must be timezone-aware, because a naive instant would make
    the resulting deadline ambiguous.

    Raises:
        ValueError: The start instant is naive, or the duration is outside the
            approved 20 to 25 minute range.
    """

    if started_at.tzinfo is None or started_at.utcoffset() is None:
        raise ValueError("The server start instant must be timezone-aware")
    if not MIN_EXAM_DURATION_MINUTES <= exam_duration_minutes <= MAX_EXAM_DURATION_MINUTES:
        raise ValueError(
            "Exam duration must be between "
            f"{MIN_EXAM_DURATION_MINUTES} and {MAX_EXAM_DURATION_MINUTES} minutes"
        )
    return started_at + timedelta(minutes=exam_duration_minutes)


def extend_deadline_for_recording_gap(
    deadline_at: datetime,
    gap_seconds: int,
) -> datetime:
    """Add a tolerated recording gap back to the deadline.

    FR-23 (page 8) and DD-09 (page 16) allow a stop of at most 120 seconds: the
    gap is recorded and added to the deadline, and the attempt is not interrupted.
    A longer stop is not tolerated here at all, because the approved behaviour for
    it is to mark the attempt ``Interrupted`` with incomplete recording, which is
    a lifecycle decision belonging to the interruption service and not to a
    deadline helper.

    Raises:
        ValueError: The gap is negative or exceeds the approved tolerance.
    """

    if gap_seconds < 0:
        raise ValueError("A recording gap cannot be negative")
    if gap_seconds > RECORDING_GAP_TOLERANCE_SECONDS:
        raise ValueError(
            "A recording gap longer than "
            f"{RECORDING_GAP_TOLERANCE_SECONDS} seconds interrupts the attempt"
        )
    return deadline_at + timedelta(seconds=gap_seconds)
