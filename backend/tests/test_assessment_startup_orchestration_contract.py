"""Issue #112: contract validation for the startup orchestration schemas.

These tests validate the *contract* only: the shape of the input and output, the
readiness rules, the outcome vocabulary, and the deadline arithmetic. They open no
database, take no lock, and start nothing.

They deliberately do not claim to prove orchestration, recording capture,
concurrency, or transaction atomicity. Those belong to Issue #120 and are not
tested here.
"""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.models.assessment_attempt import AttemptStatus
from app.models.recording_metadata import RecordingStatus
from app.schemas.assessment_startup_orchestration import (
    DEFAULT_EXAM_DURATION_MINUTES,
    MAX_EXAM_DURATION_MINUTES,
    MIN_EXAM_DURATION_MINUTES,
    RECORDING_GAP_TOLERANCE_SECONDS,
    REQUIRED_RECORDING_SOURCES,
    StartupContext,
    StartupInput,
    StartupOutcome,
    StartupPrerequisite,
    StartupResult,
    StartupSourceReadiness,
    derive_deadline,
    derive_startup_outcome,
    derive_startup_prerequisite,
    extend_deadline_for_recording_gap,
)

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


def make_input(
    *,
    attempt_id: int = 1,
    webcam: StartupSourceReadiness = StartupSourceReadiness.RECORDING,
    screen: StartupSourceReadiness = StartupSourceReadiness.RECORDING,
) -> StartupInput:
    return StartupInput(
        attempt_id=attempt_id,
        webcam_readiness=webcam,
        screen_readiness=screen,
    )


def make_context(
    *,
    exam_id: int = 7,
    duration: int = DEFAULT_EXAM_DURATION_MINUTES,
    published: bool = True,
    invitation_usable: bool = True,
    identity_verified: bool = True,
    consent_accepted: bool = True,
) -> StartupContext:
    return StartupContext(
        exam_id=exam_id,
        exam_duration_minutes=duration,
        exam_published=published,
        invitation_usable=invitation_usable,
        identity_verified=identity_verified,
        consent_accepted=consent_accepted,
    )


def make_started_result(**overrides) -> StartupResult:
    payload = dict(
        outcome=StartupOutcome.STARTED,
        attempt_id=11,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW,
        deadline_at=NOW + timedelta(minutes=25),
        first_question_available=True,
    )
    payload.update(overrides)
    return StartupResult(**payload)


# ---------------------------------------------------------------------------
# 1. Valid input
# ---------------------------------------------------------------------------


def test_valid_input_accepts_the_two_approved_sources():
    startup_input = make_input()

    assert startup_input.attempt_id == 1
    assert startup_input.webcam_readiness is StartupSourceReadiness.RECORDING
    assert startup_input.screen_readiness is StartupSourceReadiness.RECORDING


def test_valid_input_reports_both_sources_ready():
    startup_input = make_input()

    assert startup_input.all_sources_ready is True
    assert startup_input.ready_sources == REQUIRED_RECORDING_SOURCES
    assert startup_input.not_ready_sources == ()


def test_required_sources_are_exactly_webcam_and_screen():
    assert REQUIRED_RECORDING_SOURCES == ("webcam", "screen")


def test_input_rejects_a_non_positive_attempt_id():
    with pytest.raises(ValidationError):
        make_input(attempt_id=0)


def test_input_rejects_a_coerced_attempt_id():
    """A boolean or numeric string must not stand in for a database identifier."""

    with pytest.raises(ValidationError):
        StartupInput(
            attempt_id=True,
            webcam_readiness=StartupSourceReadiness.RECORDING,
            screen_readiness=StartupSourceReadiness.RECORDING,
        )

    with pytest.raises(ValidationError):
        StartupInput(
            attempt_id="11",
            webcam_readiness=StartupSourceReadiness.RECORDING,
            screen_readiness=StartupSourceReadiness.RECORDING,
        )


def test_input_rejects_an_unknown_field():
    with pytest.raises(ValidationError):
        StartupInput(
            attempt_id=1,
            webcam_readiness=StartupSourceReadiness.RECORDING,
            screen_readiness=StartupSourceReadiness.RECORDING,
            started_at=NOW,
        )


# ---------------------------------------------------------------------------
# 2. Valid complete startup
# ---------------------------------------------------------------------------


def test_both_sources_ready_and_all_prerequisites_yield_started():
    outcome = derive_startup_outcome(
        make_input(), make_context(), attempt_status=AttemptStatus.NOT_STARTED
    )

    assert outcome is StartupOutcome.STARTED
    assert outcome.is_success is True


def test_started_result_carries_the_server_clock_and_the_first_question():
    result = make_started_result()

    assert result.status is AttemptStatus.IN_PROGRESS
    assert result.started_at == NOW
    assert result.deadline_at == NOW + timedelta(minutes=25)
    assert result.first_question_available is True
    assert result.not_ready_sources == ()
    assert result.prerequisite is None


def test_started_result_requires_both_timestamps():
    with pytest.raises(ValidationError):
        make_started_result(deadline_at=None)

    with pytest.raises(ValidationError):
        make_started_result(started_at=None)


def test_started_result_requires_in_progress():
    with pytest.raises(ValidationError):
        make_started_result(status=AttemptStatus.NOT_STARTED)


def test_started_result_requires_the_first_question():
    with pytest.raises(ValidationError):
        make_started_result(first_question_available=False)


def test_started_result_rejects_a_deadline_before_the_start():
    with pytest.raises(ValidationError):
        make_started_result(deadline_at=NOW - timedelta(minutes=1))


def test_started_result_rejects_a_naive_timestamp():
    with pytest.raises(ValidationError):
        make_started_result(started_at=datetime(2026, 12, 3, 10, 0))


# ---------------------------------------------------------------------------
# 3. Partial recording initialization
# ---------------------------------------------------------------------------


def test_webcam_ready_and_screen_not_ready_is_a_screen_failure():
    outcome = derive_startup_outcome(
        make_input(screen=StartupSourceReadiness.FAILED),
        make_context(),
        attempt_status=AttemptStatus.NOT_STARTED,
    )

    assert outcome is StartupOutcome.SCREEN_NOT_READY
    assert outcome.is_success is False


def test_screen_ready_and_webcam_not_ready_is_a_webcam_failure():
    outcome = derive_startup_outcome(
        make_input(webcam=StartupSourceReadiness.FAILED),
        make_context(),
        attempt_status=AttemptStatus.NOT_STARTED,
    )

    assert outcome is StartupOutcome.WEBCAM_NOT_READY
    assert outcome.is_success is False


def test_partial_result_never_reports_in_progress():
    result = StartupResult(
        outcome=StartupOutcome.SCREEN_NOT_READY,
        attempt_id=11,
        status=AttemptStatus.NOT_STARTED,
        not_ready_sources=("screen",),
    )

    assert result.status is AttemptStatus.NOT_STARTED
    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False


def test_partial_result_cannot_claim_in_progress():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.SCREEN_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.IN_PROGRESS,
            not_ready_sources=("screen",),
        )


def test_partial_result_cannot_carry_a_clock():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            started_at=NOW,
            not_ready_sources=("webcam",),
        )


def test_single_source_failure_must_name_exactly_one_source():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=(),
        )

    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("webcam", "screen"),
        )


def test_single_source_failure_must_match_the_outcome():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("screen",),
        )


# ---------------------------------------------------------------------------
# 4. Webcam-only and screen-only readiness
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "not_ready",
    [
        StartupSourceReadiness.MISSING,
        StartupSourceReadiness.PENDING,
        StartupSourceReadiness.STARTING,
        StartupSourceReadiness.INTERRUPTED,
        StartupSourceReadiness.FAILED,
        StartupSourceReadiness.COMPLETED,
    ],
)
def test_no_non_recording_status_counts_as_ready(not_ready):
    """Every value other than Recording blocks startup, including Completed."""

    assert not_ready.is_ready is False

    outcome = derive_startup_outcome(
        make_input(webcam=not_ready),
        make_context(),
        attempt_status=AttemptStatus.NOT_STARTED,
    )

    assert outcome is StartupOutcome.WEBCAM_NOT_READY


def test_webcam_only_ready_reports_the_screen_as_unready():
    startup_input = make_input(screen=StartupSourceReadiness.PENDING)

    assert startup_input.ready_sources == ("webcam",)
    assert startup_input.not_ready_sources == ("screen",)
    assert startup_input.all_sources_ready is False


def test_screen_only_ready_reports_the_webcam_as_unready():
    startup_input = make_input(webcam=StartupSourceReadiness.INTERRUPTED)

    assert startup_input.ready_sources == ("screen",)
    assert startup_input.not_ready_sources == ("webcam",)
    assert startup_input.all_sources_ready is False


def test_both_sources_not_ready_is_reported_separately():
    outcome = derive_startup_outcome(
        make_input(
            webcam=StartupSourceReadiness.FAILED,
            screen=StartupSourceReadiness.PENDING,
        ),
        make_context(),
        attempt_status=AttemptStatus.NOT_STARTED,
    )

    assert outcome is StartupOutcome.RECORDING_NOT_READY

    result = StartupResult(
        outcome=outcome,
        attempt_id=11,
        status=AttemptStatus.NOT_STARTED,
        not_ready_sources=("webcam", "screen"),
    )
    assert result.not_ready_sources == ("webcam", "screen")


def test_recording_not_ready_requires_both_sources():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.RECORDING_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("webcam",),
        )


# ---------------------------------------------------------------------------
# 5. Readiness mapping from the persisted recording status
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(RecordingStatus))
def test_every_recording_status_maps_to_a_readiness_value(status):
    readiness = StartupSourceReadiness.from_recording_status(status)

    assert readiness.value == status.value
    assert readiness.is_ready is (status is RecordingStatus.RECORDING)


def test_absent_metadata_maps_to_missing_not_pending():
    """No row is Missing; a row that has not started is Pending."""

    assert StartupSourceReadiness.from_recording_status(None) is StartupSourceReadiness.MISSING
    assert (
        StartupSourceReadiness.from_recording_status(RecordingStatus.PENDING)
        is StartupSourceReadiness.PENDING
    )


def test_readiness_covers_exactly_the_six_statuses_plus_missing():
    values = {member.value for member in StartupSourceReadiness}
    statuses = {status.value for status in RecordingStatus}

    assert statuses.issubset(values)
    assert values - statuses == {"Missing"}


# ---------------------------------------------------------------------------
# 6. Duplicate startup representation
# ---------------------------------------------------------------------------


def test_an_in_progress_attempt_is_resumed_not_restarted():
    outcome = derive_startup_outcome(
        make_input(), make_context(), attempt_status=AttemptStatus.IN_PROGRESS
    )

    assert outcome is StartupOutcome.RESUMED
    assert outcome.is_success is True


def test_resumed_result_returns_the_unchanged_clock():
    original_deadline = NOW + timedelta(minutes=12)

    result = StartupResult(
        outcome=StartupOutcome.RESUMED,
        attempt_id=11,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW,
        deadline_at=original_deadline,
        first_question_available=True,
    )

    assert result.started_at == NOW
    assert result.deadline_at == original_deadline


def test_resumed_does_not_require_recording_to_be_ready_again():
    """Section 5.3 allows re-entry while In Progress; readiness is not re-gated."""

    outcome = derive_startup_outcome(
        make_input(
            webcam=StartupSourceReadiness.INTERRUPTED,
            screen=StartupSourceReadiness.RECORDING,
        ),
        make_context(),
        attempt_status=AttemptStatus.IN_PROGRESS,
    )

    assert outcome is StartupOutcome.RESUMED


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_terminal_attempt_is_not_startable(status):
    outcome = derive_startup_outcome(
        make_input(), make_context(), attempt_status=status
    )

    assert outcome is StartupOutcome.NOT_STARTABLE
    assert outcome.is_success is False


def test_resumed_does_not_assert_the_deadline_has_not_passed():
    """The derivation takes no clock, so the deadline check belongs to the caller.

    ``RESUMED`` means "already In Progress", not "resumable right now". Issue
    #110's validation service owns the deadline comparison; this contract must
    not pretend to have made it.
    """

    outcome = derive_startup_outcome(
        make_input(), make_context(), attempt_status=AttemptStatus.IN_PROGRESS
    )

    assert outcome is StartupOutcome.RESUMED

    import inspect

    signature = inspect.signature(derive_startup_outcome)
    assert "now" not in signature.parameters
    assert "deadline_at" not in signature.parameters


def test_resumed_does_not_re_evaluate_the_recording_readiness_gate():
    """Readiness is consulted only on the Not Started path.

    A re-entering candidate whose sources are both unusable still derives
    ``RESUMED``, because the attempt is already ``In Progress``. Whether re-entry
    should re-gate on recording is an open product decision, not a rule this
    contract enforces.
    """

    outcome = derive_startup_outcome(
        make_input(
            webcam=StartupSourceReadiness.FAILED,
            screen=StartupSourceReadiness.FAILED,
        ),
        make_context(),
        attempt_status=AttemptStatus.IN_PROGRESS,
    )

    assert outcome is StartupOutcome.RESUMED


def test_resumed_does_not_re_evaluate_prerequisites():
    """An In Progress attempt resumes even if a prerequisite flag is now false."""

    outcome = derive_startup_outcome(
        make_input(),
        make_context(consent_accepted=False, invitation_usable=False),
        attempt_status=AttemptStatus.IN_PROGRESS,
    )

    assert outcome is StartupOutcome.RESUMED


def test_the_resumed_documentation_does_not_claim_a_readiness_or_deadline_check():
    """Guard the documentation itself, since the wrong claim was the defect.

    The docstrings must not describe ``RESUMED`` as requiring ready sources or a
    verified deadline. This test reads the source text so a future edit cannot
    quietly reintroduce the misleading wording.
    """

    import app.schemas.assessment_startup_orchestration as contract

    resumed_doc = (contract.StartupOutcome.__doc__ or "").lower()
    derive_doc = (contract.derive_startup_outcome.__doc__ or "").lower()

    # Both docstrings must state the deadline disclaimer.
    for doc in (resumed_doc, derive_doc):
        assert "deadline" in doc
        assert "does not prove the deadline" in doc or "deadline eligibility" in doc

    # Both must state that readiness is not re-evaluated on the resume path.
    for doc in (resumed_doc, derive_doc):
        assert "re-evaluated" in doc or "not consulted" in doc or "re-gat" in doc

    # The old, wrong claims must be gone.
    assert "only when every prerequisite holds and both sources are ready" not in derive_doc
    assert "still inside its deadline" not in derive_doc
    assert "already ``in progress`` and still inside" not in resumed_doc


NOT_STARTABLE_STATUSES = (
    AttemptStatus.SUBMITTED,
    AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED,
    AttemptStatus.CANCELLED,
)


@pytest.mark.parametrize("status", NOT_STARTABLE_STATUSES)
def test_not_startable_result_preserves_the_terminal_status(status):
    """The result preserves the terminal lifecycle state that blocked startup."""

    result = StartupResult(
        outcome=StartupOutcome.NOT_STARTABLE,
        attempt_id=11,
        status=status,
    )

    assert result.status is status
    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False


@pytest.mark.parametrize(
    "status", [AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS]
)
def test_not_startable_rejects_non_terminal_status(status):
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.NOT_STARTABLE,
            attempt_id=11,
            status=status,
        )


FAILURE_OUTCOMES = (
    StartupOutcome.WEBCAM_NOT_READY,
    StartupOutcome.SCREEN_NOT_READY,
    StartupOutcome.RECORDING_NOT_READY,
    StartupOutcome.PREREQUISITE_NOT_MET,
)

NON_NOT_STARTED_STATUSES = (
    AttemptStatus.IN_PROGRESS,
    AttemptStatus.SUBMITTED,
    AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED,
    AttemptStatus.CANCELLED,
)


def failure_payload(outcome: StartupOutcome, status: AttemptStatus) -> dict:
    """The minimum coherent payload for a failure outcome at a given status."""

    payload = {"outcome": outcome, "attempt_id": 11, "status": status}
    if outcome is StartupOutcome.WEBCAM_NOT_READY:
        payload["not_ready_sources"] = ("webcam",)
    elif outcome is StartupOutcome.SCREEN_NOT_READY:
        payload["not_ready_sources"] = ("screen",)
    elif outcome is StartupOutcome.RECORDING_NOT_READY:
        payload["not_ready_sources"] = ("webcam", "screen")
    elif outcome is StartupOutcome.PREREQUISITE_NOT_MET:
        payload["prerequisite"] = StartupPrerequisite.CONSENT_NOT_ACCEPTED
    return payload


@pytest.mark.parametrize("outcome", FAILURE_OUTCOMES)
@pytest.mark.parametrize("status", NON_NOT_STARTED_STATUSES)
def test_every_initial_startup_failure_rejects_a_non_not_started_status(outcome, status):
    """Initial prerequisite/recording failures leave the attempt Not Started."""

    with pytest.raises(ValidationError):
        StartupResult(**failure_payload(outcome, status))


@pytest.mark.parametrize("outcome", FAILURE_OUTCOMES)
def test_every_initial_startup_failure_accepts_not_started(outcome):
    """Prerequisite and recording failures leave the attempt Not Started."""

    result = StartupResult(**failure_payload(outcome, AttemptStatus.NOT_STARTED))

    assert result.outcome is outcome
    assert result.status is AttemptStatus.NOT_STARTED
    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False


def test_a_failure_outcome_rejects_in_progress_specifically():
    """In Progress is the most tempting wrong answer, so it gets its own test."""

    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.RECORDING_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.IN_PROGRESS,
            not_ready_sources=("webcam", "screen"),
        )


def test_the_success_outcomes_are_unaffected_by_the_lifecycle_rule():
    """Started and Resumed still require In Progress and are still successful."""

    assert make_started_result().status is AttemptStatus.IN_PROGRESS

    resumed = StartupResult(
        outcome=StartupOutcome.RESUMED,
        attempt_id=11,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW,
        deadline_at=NOW + timedelta(minutes=10),
        first_question_available=True,
    )
    assert resumed.outcome.is_success is True


def test_resumed_does_not_require_ready_recording_sources():
    """The lifecycle rule must not be read as a readiness requirement."""

    resumed = StartupResult(
        outcome=StartupOutcome.RESUMED,
        attempt_id=11,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW,
        deadline_at=NOW + timedelta(minutes=10),
        first_question_available=True,
        not_ready_sources=(),
    )

    assert resumed.not_ready_sources == ()
    assert resumed.outcome is StartupOutcome.RESUMED


# ---------------------------------------------------------------------------
# 7. Prerequisites
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "context_kwargs, expected",
    [
        ({"published": False}, StartupPrerequisite.EXAM_NOT_PUBLISHED),
        ({"invitation_usable": False}, StartupPrerequisite.INVITATION_NOT_USABLE),
        ({"identity_verified": False}, StartupPrerequisite.IDENTITY_NOT_VERIFIED),
        ({"consent_accepted": False}, StartupPrerequisite.CONSENT_NOT_ACCEPTED),
    ],
)
def test_each_prerequisite_is_named(context_kwargs, expected):
    context = make_context(**context_kwargs)

    assert derive_startup_prerequisite(context) is expected

    outcome = derive_startup_outcome(
        make_input(), context, attempt_status=AttemptStatus.NOT_STARTED
    )
    assert outcome is StartupOutcome.PREREQUISITE_NOT_MET


def test_prerequisites_are_checked_before_recording():
    """A prerequisite failure outranks a recording failure."""

    outcome = derive_startup_outcome(
        make_input(webcam=StartupSourceReadiness.FAILED),
        make_context(consent_accepted=False),
        attempt_status=AttemptStatus.NOT_STARTED,
    )

    assert outcome is StartupOutcome.PREREQUISITE_NOT_MET


def test_prerequisite_failure_must_name_the_prerequisite():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.PREREQUISITE_NOT_MET,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
        )


def test_only_a_prerequisite_failure_names_a_prerequisite():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            prerequisite=StartupPrerequisite.CONSENT_NOT_ACCEPTED,
            not_ready_sources=("webcam",),
        )


def test_prerequisite_failure_carries_no_clock_and_no_question():
    result = StartupResult(
        outcome=StartupOutcome.PREREQUISITE_NOT_MET,
        attempt_id=11,
        status=AttemptStatus.NOT_STARTED,
        prerequisite=StartupPrerequisite.IDENTITY_NOT_VERIFIED,
    )

    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False


# ---------------------------------------------------------------------------
# 8. Invalid source and status values
# ---------------------------------------------------------------------------


def test_an_unknown_readiness_value_is_refused():
    with pytest.raises(ValidationError):
        StartupInput(
            attempt_id=1,
            webcam_readiness="Paused",
            screen_readiness=StartupSourceReadiness.RECORDING,
        )


def test_an_unknown_source_name_in_the_result_is_refused():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.WEBCAM_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("microphone",),
        )


def test_a_repeated_source_name_is_refused():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.RECORDING_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("webcam", "webcam"),
        )


def test_an_unknown_outcome_is_refused():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome="Partially Started",
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
        )


def test_no_outcome_reports_a_partial_start_as_success():
    """No member of the outcome vocabulary is a partial success."""

    for outcome in StartupOutcome:
        if outcome.is_success:
            assert outcome in (StartupOutcome.STARTED, StartupOutcome.RESUMED)


# ---------------------------------------------------------------------------
# 9. No microphone source
# ---------------------------------------------------------------------------


def test_the_contract_has_no_microphone_source():
    assert "microphone" not in REQUIRED_RECORDING_SOURCES
    assert "audio" not in REQUIRED_RECORDING_SOURCES
    assert len(REQUIRED_RECORDING_SOURCES) == 2


def test_the_readiness_vocabulary_has_no_microphone_state():
    joined = " ".join(member.value.lower() for member in StartupSourceReadiness)

    assert "microphone" not in joined
    assert "audio" not in joined


def test_the_result_cannot_represent_a_microphone_source():
    with pytest.raises(ValidationError):
        StartupResult(
            outcome=StartupOutcome.RECORDING_NOT_READY,
            attempt_id=11,
            status=AttemptStatus.NOT_STARTED,
            not_ready_sources=("webcam", "microphone"),
        )


# ---------------------------------------------------------------------------
# 10. No sensitive storage or token fields
# ---------------------------------------------------------------------------


def test_the_input_exposes_no_credential_or_storage_field():
    fields = set(StartupInput.model_fields)

    assert fields == {"attempt_id", "webcam_readiness", "screen_readiness"}
    for forbidden in (
        "token",
        "token_hash",
        "storage_reference",
        "storage_path",
        "bucket",
        "provider",
        "media_type",
        "candidate_id",
        "candidate_code",
        "exam_id",
        "invitation_id",
        "started_at",
        "deadline_at",
    ):
        assert forbidden not in fields


def test_the_result_exposes_no_credential_or_storage_field():
    fields = set(StartupResult.model_fields)

    for forbidden in (
        "token",
        "token_hash",
        "storage_reference",
        "storage_path",
        "bucket",
        "provider",
        "media_type",
        "candidate_id",
        "candidate_code",
        "question",
        "question_text",
        "answer_key",
        "score",
    ):
        assert forbidden not in fields


def test_the_context_exposes_no_credential_field():
    fields = set(StartupContext.model_fields)

    assert fields == {
        "exam_id",
        "exam_duration_minutes",
        "exam_published",
        "invitation_usable",
        "identity_verified",
        "consent_accepted",
    }


def test_the_result_serializes_without_a_token_or_storage_reference():
    payload = make_started_result().model_dump()

    for forbidden in ("token", "token_hash", "storage_reference", "storage_path"):
        assert forbidden not in payload


# ---------------------------------------------------------------------------
# 11. Deadline derivation
# ---------------------------------------------------------------------------


def test_the_default_duration_is_twenty_five_minutes():
    assert DEFAULT_EXAM_DURATION_MINUTES == 25
    assert MIN_EXAM_DURATION_MINUTES == 20
    assert MAX_EXAM_DURATION_MINUTES == 25


def test_the_deadline_is_the_server_start_plus_the_duration():
    assert derive_deadline(NOW, 25) == NOW + timedelta(minutes=25)
    assert derive_deadline(NOW, 20) == NOW + timedelta(minutes=20)


@pytest.mark.parametrize("duration", [19, 26, 0, -25])
def test_a_duration_outside_the_approved_range_is_refused(duration):
    with pytest.raises(ValueError):
        derive_deadline(NOW, duration)


def test_a_naive_start_instant_is_refused():
    with pytest.raises(ValueError):
        derive_deadline(datetime(2026, 12, 3, 10, 0), 25)


def test_the_context_refuses_a_duration_outside_the_approved_range():
    with pytest.raises(ValidationError):
        make_context(duration=19)

    with pytest.raises(ValidationError):
        make_context(duration=26)


def test_the_context_accepts_both_range_boundaries():
    assert make_context(duration=20).exam_duration_minutes == 20
    assert make_context(duration=25).exam_duration_minutes == 25


# ---------------------------------------------------------------------------
# 12. Recording gap tolerance
# ---------------------------------------------------------------------------


def test_the_gap_tolerance_is_one_hundred_and_twenty_seconds():
    assert RECORDING_GAP_TOLERANCE_SECONDS == 120


def test_a_tolerated_gap_extends_the_deadline():
    deadline = NOW + timedelta(minutes=25)

    assert extend_deadline_for_recording_gap(deadline, 0) == deadline
    assert extend_deadline_for_recording_gap(deadline, 120) == deadline + timedelta(
        seconds=120
    )


def test_a_gap_longer_than_the_tolerance_is_refused():
    """A longer stop interrupts the attempt; it is not a deadline adjustment."""

    with pytest.raises(ValueError):
        extend_deadline_for_recording_gap(NOW, 121)


def test_a_negative_gap_is_refused():
    with pytest.raises(ValueError):
        extend_deadline_for_recording_gap(NOW, -1)


# ---------------------------------------------------------------------------
# 13. The contract does not implement orchestration
# ---------------------------------------------------------------------------


def test_the_module_imports_no_database_session():
    """A contract module must not be able to open a transaction."""

    import app.schemas.assessment_startup_orchestration as contract

    source = contract.__doc__ or ""
    assert "Issue #120 owns the orchestration service" in source

    for forbidden in ("Session", "begin_nested", "commit", "flush"):
        assert not hasattr(contract, forbidden)


def test_the_derive_functions_are_pure():
    """Deriving an outcome twice from the same inputs gives the same answer."""

    startup_input = make_input(screen=StartupSourceReadiness.FAILED)
    context = make_context()

    first = derive_startup_outcome(
        startup_input, context, attempt_status=AttemptStatus.NOT_STARTED
    )
    second = derive_startup_outcome(
        startup_input, context, attempt_status=AttemptStatus.NOT_STARTED
    )

    assert first is second
