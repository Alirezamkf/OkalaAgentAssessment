"""Issue #113: validation tests for the recording initialization and session schemas.

These tests validate the *contract* only: the accepted sources, the identifier
rules, the six approved statuses, the derived readiness conclusion, the explicit
partial-initialization state, and the privacy boundary. They open no database,
take no lock, persist nothing, and initialize no recording. The initialization
service, the interruption/recovery service, and the startup orchestration belong
to later issues and are not tested here.

The tests deliberately do not weaken or restate the ORM lifecycle. The status
vocabulary and its transitions are asserted to come from
``app.models.recording_metadata``, and the readiness conclusion is asserted to
agree with Issue #112's ``StartupSourceReadiness`` for every one of the six
statuses, so the two contracts cannot drift apart without a failure here.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.schemas.assessment_startup_orchestration import (
    REQUIRED_RECORDING_SOURCES,
    StartupInput,
    StartupSourceReadiness,
)
from app.schemas.recording_session import (
    MAX_MEDIA_TYPE_LENGTH,
    RECORDING_SOURCES,
    RecordingInitializationOutcome,
    RecordingInitializationRequest,
    RecordingSessionResponse,
    RecordingSource,
    RecordingSourceResult,
)

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
SESSION_ID = UUID("8f14e45f-ceea-467a-9f0b-1a2b3c4d5e6f")

# The six approved statuses, in the order the Recording Status Contract lists
# them. Written out here so a change to the enum is a visible test failure rather
# than something the tests silently follow.
APPROVED_STATUSES = [
    "Pending",
    "Starting",
    "Recording",
    "Interrupted",
    "Failed",
    "Completed",
]


def make_result(
    source: str = "webcam",
    status: RecordingStatus = RecordingStatus.RECORDING,
    **overrides: object,
) -> RecordingSourceResult:
    """Build one source result, defaulting to a ready webcam."""

    payload: dict[str, object] = {"source": source, "status": status}
    payload.update(overrides)
    return RecordingSourceResult(**payload)


def make_session(
    webcam: RecordingStatus = RecordingStatus.RECORDING,
    screen: RecordingStatus = RecordingStatus.RECORDING,
    *,
    order: tuple[str, str] = ("webcam", "screen"),
) -> RecordingSessionResponse:
    """Build a two-source session from a status per source."""

    statuses = {"webcam": webcam, "screen": screen}
    return RecordingSessionResponse(
        session_id=SESSION_ID,
        attempt_id=7,
        sources=tuple(make_result(source, statuses[source]) for source in order),
    )


# ---------------------------------------------------------------------------
# A/B. Recording source
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_valid_source_is_accepted(source: str) -> None:
    result = make_result(source)

    assert result.source is RecordingSource(source)
    assert result.source.value == source


def test_required_sources_are_exactly_webcam_and_screen() -> None:
    assert [source.value for source in RECORDING_SOURCES] == ["webcam", "screen"]
    assert [source.value for source in RecordingSource] == ["webcam", "screen"]
    assert tuple(source.value for source in RECORDING_SOURCES) == (
        REQUIRED_RECORDING_SOURCES
    )


def test_microphone_is_not_a_recording_source() -> None:
    assert "microphone" not in [source.value for source in RecordingSource]
    with pytest.raises(ValueError):
        RecordingSource("microphone")


@pytest.mark.parametrize(
    "source",
    ["microphone", "Microphone", "WEBCAM", "Screen", "webcam ", " webcam", "", "camera", "display", "audio"],
)
def test_arbitrary_source_values_are_rejected(source: str) -> None:
    with pytest.raises(ValidationError):
        make_result(source)
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=1, session_id=SESSION_ID, source=source
        )


def test_source_is_not_coerced_from_a_non_string() -> None:
    for value in (1, 0, True, None, ["webcam"], {"source": "webcam"}):
        with pytest.raises(ValidationError):
            make_result(value)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# B. Recording initialization request
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_initialization_request_accepts_one_approved_source(source: str) -> None:
    request = RecordingInitializationRequest(
        attempt_id=42, session_id=SESSION_ID, source=source
    )

    assert request.attempt_id == 42
    assert request.session_id == SESSION_ID
    assert request.source is RecordingSource(source)


@pytest.mark.parametrize("attempt_id", [0, -1, -42])
def test_non_positive_attempt_id_is_rejected(attempt_id: int) -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=attempt_id, session_id=SESSION_ID, source="webcam"
        )


@pytest.mark.parametrize("attempt_id", [True, False])
def test_boolean_attempt_id_is_rejected(attempt_id: bool) -> None:
    """``PositiveInt`` would accept ``True`` as ``1``; ``StrictInt`` does not."""

    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=attempt_id, session_id=SESSION_ID, source="webcam"
        )


@pytest.mark.parametrize("attempt_id", ["17", "0", " 17 ", "1.0", 1.0, [1]])
def test_string_and_float_attempt_id_are_rejected(attempt_id: object) -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=attempt_id, session_id=SESSION_ID, source="webcam"
        )


def test_missing_attempt_id_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(session_id=SESSION_ID, source="webcam")


def test_missing_session_id_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(attempt_id=1, source="webcam")


@pytest.mark.parametrize(
    "session_id",
    ["", "not-a-uuid", "12345", 12345, None, "8f14e45f-ceea-467a-9f0b", True],
)
def test_invalid_session_id_is_rejected(session_id: object) -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=1, session_id=session_id, source="webcam"
        )


def test_session_id_accepts_a_uuid_string_and_normalizes_it() -> None:
    request = RecordingInitializationRequest(
        attempt_id=1, session_id=str(SESSION_ID), source="webcam"
    )

    assert request.session_id == SESSION_ID
    assert isinstance(request.session_id, UUID)


def test_missing_source_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingInitializationRequest(attempt_id=1, session_id=SESSION_ID)


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "Recording"),
        ("recording_status", "Recording"),
        ("is_ready", True),
        ("ready", True),
        ("storage_reference", "/var/recordings/1.webm"),
        ("storage_provider", "s3"),
        ("bucket", "okala-recordings"),
        ("credential", "AKIAEXAMPLE"),
        ("token", "a" * 43),
        ("candidate_id", 5),
        ("exam_id", 3),
        ("invitation_id", 9),
        ("started_at", NOW.isoformat()),
        ("deadline_at", NOW.isoformat()),
        ("sources", []),
    ],
)
def test_initialization_request_rejects_unknown_and_sensitive_fields(
    field: str, value: object
) -> None:
    """A client cannot assert readiness, status, storage, or identity.

    FR-16 (page 8) makes readiness a server-side conclusion, so a smuggled
    ``is_ready`` or ``status`` must be refused rather than ignored.
    """

    with pytest.raises(ValidationError):
        RecordingInitializationRequest(
            attempt_id=1, session_id=SESSION_ID, source="webcam", **{field: value}
        )


# ---------------------------------------------------------------------------
# C. Per-source initialization result
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(RecordingStatus))
def test_every_approved_status_is_representable(status: RecordingStatus) -> None:
    result = make_result("webcam", status)

    assert result.status is status


@pytest.mark.parametrize(
    "status",
    ["Initializing", "Active", "Terminated", "unknown", "RECORDING", "recording", "", "Failed ", "Paused"],
)
def test_invalid_recording_status_is_rejected(status: str) -> None:
    with pytest.raises(ValidationError):
        make_result("webcam", status)  # type: ignore[arg-type]


def test_status_is_not_coerced_from_a_non_string() -> None:
    for value in (1, 0, True, None, ["Recording"]):
        with pytest.raises(ValidationError):
            make_result("webcam", value)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "status,expected",
    [
        (RecordingStatus.PENDING, RecordingInitializationOutcome.PENDING),
        (RecordingStatus.STARTING, RecordingInitializationOutcome.INITIALIZED),
        (RecordingStatus.RECORDING, RecordingInitializationOutcome.INITIALIZED),
        (RecordingStatus.INTERRUPTED, RecordingInitializationOutcome.INITIALIZED),
        (RecordingStatus.FAILED, RecordingInitializationOutcome.FAILED),
        (RecordingStatus.COMPLETED, RecordingInitializationOutcome.INITIALIZED),
    ],
)
def test_outcome_is_derived_from_the_approved_status(
    status: RecordingStatus, expected: RecordingInitializationOutcome
) -> None:
    assert make_result("webcam", status).outcome is expected


def test_outcome_mapping_is_total_over_the_six_statuses() -> None:
    """No approved status falls through the classification."""

    classified = {
        RecordingInitializationOutcome.from_recording_status(status)
        for status in RecordingStatus
    }

    assert classified == set(RecordingInitializationOutcome)
    assert len(list(RecordingStatus)) == 6


@pytest.mark.parametrize(
    "status,ready",
    [
        (RecordingStatus.PENDING, False),
        (RecordingStatus.STARTING, False),
        (RecordingStatus.RECORDING, True),
        (RecordingStatus.INTERRUPTED, False),
        (RecordingStatus.FAILED, False),
        (RecordingStatus.COMPLETED, False),
    ],
)
def test_only_recording_status_is_ready(
    status: RecordingStatus, ready: bool
) -> None:
    """``Completed`` is not ready: a source that finished is not capturing."""

    assert make_result("webcam", status).is_ready is ready


def test_interrupted_source_is_not_ready() -> None:
    assert make_result("webcam", RecordingStatus.INTERRUPTED).is_ready is False


def test_completed_source_is_not_ready_for_assessment_startup() -> None:
    assert make_result("webcam", RecordingStatus.COMPLETED).is_ready is False


@pytest.mark.parametrize("field", ["storage_reference", "storage_provider", "bucket", "credential", "path", "url", "token"])
def test_per_source_result_rejects_storage_and_secret_fields(field: str) -> None:
    with pytest.raises(ValidationError):
        make_result("webcam", RecordingStatus.RECORDING, **{field: "x"})


@pytest.mark.parametrize(
    "media_type",
    [
        "video/webm",
        "video/mp4",
        "application/octet-stream",
        "video/webm;codecs=vp9",
        "video/webm;codecs=vp8,opus",
        "video/webm; codecs=vp9",
    ],
)
def test_well_formed_media_type_is_accepted(media_type: str) -> None:
    assert make_result("webcam", media_type=media_type).media_type == media_type


@pytest.mark.parametrize(
    "media_type",
    [
        "/var/recordings/17/webcam.webm",
        "C:\\recordings\\17.webm",
        "s3://okala-recordings/17/webcam.webm",
        "gs://bucket/key",
        "recordings/17/webcam.webm",
        "video",
        "video/",
        "/webm",
        "",
        "video/webm ",
        " video/webm",
        "video/webm\n",
        "https://cdn.example.com/a.webm",
    ],
)
def test_media_type_cannot_carry_a_private_path(media_type: str) -> None:
    """The only free-text field must not become a storage path.

    ``/var/recordings/17/webcam.webm``, ``C:\\recordings\\17.webm``, and
    ``s3://bucket/key`` are the shapes a leaked ``storage_reference`` would take.
    """

    with pytest.raises(ValidationError):
        make_result("webcam", media_type=media_type)


def test_media_type_is_bounded_to_the_column_length() -> None:
    too_long = "video/" + "a" * MAX_MEDIA_TYPE_LENGTH

    with pytest.raises(ValidationError):
        make_result("webcam", media_type=too_long)
    assert MAX_MEDIA_TYPE_LENGTH == RecordingMetadata.__table__.c.media_type.type.length


@pytest.mark.parametrize("size", [0, 1, 1024, 10**12])
def test_non_negative_file_size_is_accepted(size: int) -> None:
    assert make_result("webcam", file_size_bytes=size).file_size_bytes == size


@pytest.mark.parametrize("size", [-1, -1024, True, False, "1024", 1.5])
def test_invalid_file_size_is_rejected(size: object) -> None:
    with pytest.raises(ValidationError):
        make_result("webcam", file_size_bytes=size)


def test_timezone_aware_timestamps_are_accepted() -> None:
    result = make_result(
        "webcam",
        RecordingStatus.COMPLETED,
        started_at=NOW,
        ended_at=NOW + timedelta(minutes=25),
    )

    assert result.started_at == NOW
    assert result.ended_at == NOW + timedelta(minutes=25)


@pytest.mark.parametrize("field", ["started_at", "ended_at"])
def test_naive_timestamp_is_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        make_result("webcam", **{field: datetime(2026, 12, 3, 10, 0)})


def test_end_before_start_is_rejected() -> None:
    with pytest.raises(ValidationError):
        make_result(
            "webcam",
            RecordingStatus.COMPLETED,
            started_at=NOW,
            ended_at=NOW - timedelta(seconds=1),
        )


def test_end_equal_to_start_is_accepted() -> None:
    """The database constraint allows ``ended_at >= started_at``."""

    result = make_result(
        "webcam", RecordingStatus.COMPLETED, started_at=NOW, ended_at=NOW
    )

    assert result.ended_at == result.started_at


def test_pending_source_may_carry_no_clock() -> None:
    result = make_result("webcam", RecordingStatus.PENDING)

    assert result.started_at is None
    assert result.ended_at is None
    assert result.outcome is RecordingInitializationOutcome.PENDING


# ---------------------------------------------------------------------------
# D. Recording session response
# ---------------------------------------------------------------------------


def test_valid_session_containing_both_sources() -> None:
    session = make_session()

    assert session.session_id == SESSION_ID
    assert session.attempt_id == 7
    assert len(session.sources) == 2
    assert session.webcam.source is RecordingSource.WEBCAM
    assert session.screen.source is RecordingSource.SCREEN


def test_session_accepts_either_source_order() -> None:
    session = make_session(order=("screen", "webcam"))

    assert session.webcam.source is RecordingSource.WEBCAM
    assert session.screen.source is RecordingSource.SCREEN


def test_session_requires_a_session_id() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            attempt_id=7,
            sources=(make_result("webcam"), make_result("screen")),
        )


def test_session_requires_an_attempt_id() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            sources=(make_result("webcam"), make_result("screen")),
        )


@pytest.mark.parametrize("attempt_id", [0, -1, True, "7", 7.0])
def test_session_rejects_an_invalid_attempt_id(attempt_id: object) -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=attempt_id,
            sources=(make_result("webcam"), make_result("screen")),
        )


def test_duplicate_webcam_entry_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(
                make_result("webcam"),
                make_result("webcam", RecordingStatus.FAILED),
                make_result("screen"),
            ),
        )


def test_duplicate_screen_entry_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(
                make_result("webcam"),
                make_result("screen"),
                make_result("screen", RecordingStatus.PENDING),
            ),
        )


def test_missing_webcam_entry_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(make_result("screen"),),
        )


def test_missing_screen_entry_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(make_result("webcam"),),
        )


def test_empty_session_is_rejected() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID, attempt_id=7, sources=()
        )


def test_session_rejects_an_unknown_source_entry() -> None:
    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(make_result("webcam"), make_result("microphone")),
        )


@pytest.mark.parametrize("field", ["ready", "partially_initialized", "failed_sources", "not_ready_sources", "webcam", "screen"])
def test_session_rejects_client_supplied_derived_fields(field: str) -> None:
    """Readiness is derived, never accepted from the caller."""

    with pytest.raises(ValidationError):
        RecordingSessionResponse(
            session_id=SESSION_ID,
            attempt_id=7,
            sources=(make_result("webcam"), make_result("screen")),
            **{field: True},
        )


def test_both_sources_recording_produces_a_ready_session() -> None:
    session = make_session()

    assert session.ready is True
    assert session.partially_initialized is False
    assert session.failed_sources == ()
    assert session.not_ready_sources == ()


def test_webcam_recording_with_screen_failed_is_a_partial_failure() -> None:
    session = make_session(RecordingStatus.RECORDING, RecordingStatus.FAILED)

    assert session.ready is False
    assert session.partially_initialized is True
    assert session.failed_sources == ("screen",)
    assert session.not_ready_sources == ("screen",)
    assert session.webcam.is_ready is True
    assert session.screen.outcome is RecordingInitializationOutcome.FAILED


def test_screen_recording_with_webcam_failed_is_a_partial_failure() -> None:
    session = make_session(RecordingStatus.FAILED, RecordingStatus.RECORDING)

    assert session.ready is False
    assert session.partially_initialized is True
    assert session.failed_sources == ("webcam",)
    assert session.not_ready_sources == ("webcam",)
    assert session.screen.is_ready is True
    assert session.webcam.outcome is RecordingInitializationOutcome.FAILED


def test_both_sources_pending_is_not_ready_and_not_partial() -> None:
    session = make_session(RecordingStatus.PENDING, RecordingStatus.PENDING)

    assert session.ready is False
    assert session.partially_initialized is False
    assert session.not_ready_sources == ("webcam", "screen")
    assert session.failed_sources == ()


def test_both_sources_failed_is_not_ready_and_not_partial() -> None:
    session = make_session(RecordingStatus.FAILED, RecordingStatus.FAILED)

    assert session.ready is False
    assert session.partially_initialized is False
    assert session.failed_sources == ("webcam", "screen")


@pytest.mark.parametrize(
    "status",
    [
        RecordingStatus.PENDING,
        RecordingStatus.STARTING,
        RecordingStatus.INTERRUPTED,
        RecordingStatus.FAILED,
        RecordingStatus.COMPLETED,
    ],
)
def test_a_single_non_recording_source_blocks_readiness(
    status: RecordingStatus,
) -> None:
    """Only ``Recording`` is ready, so any other status on one source blocks it."""

    session = make_session(RecordingStatus.RECORDING, status)

    assert session.ready is False
    assert session.partially_initialized is True


def test_one_recording_source_is_never_reported_as_ready() -> None:
    """FR-14 (page 7): camera and screen sharing are jointly necessary."""

    for other in RecordingStatus:
        if other is RecordingStatus.RECORDING:
            continue
        assert make_session(RecordingStatus.RECORDING, other).ready is False
        assert make_session(other, RecordingStatus.RECORDING).ready is False


def test_interrupted_session_is_not_ready() -> None:
    session = make_session(RecordingStatus.INTERRUPTED, RecordingStatus.RECORDING)

    assert session.ready is False
    assert session.partially_initialized is True


def test_completed_session_is_not_ready_for_startup() -> None:
    session = make_session(RecordingStatus.COMPLETED, RecordingStatus.COMPLETED)

    assert session.ready is False
    assert session.partially_initialized is False


def test_not_ready_sources_are_ordered_by_the_approved_source_order() -> None:
    forward = make_session(RecordingStatus.PENDING, RecordingStatus.FAILED)
    reverse = make_session(
        RecordingStatus.PENDING, RecordingStatus.FAILED, order=("screen", "webcam")
    )

    assert forward.not_ready_sources == ("webcam", "screen")
    assert reverse.not_ready_sources == ("webcam", "screen")
    assert forward.failed_sources == ("screen",)


# ---------------------------------------------------------------------------
# E. Metadata and privacy
# ---------------------------------------------------------------------------


def test_serialization_contains_no_secret_or_private_path() -> None:
    """The persisted ``storage_reference`` must not reach the session payload."""

    dumped = make_session().model_dump_json()

    for forbidden in (
        "storage_reference",
        "storage_provider",
        "bucket",
        "credential",
        "secret",
        "token",
        "candidate",
        "s3://",
        "gs://",
        "/var/",
        "C:\\\\",
    ):
        assert forbidden not in dumped


def test_serialized_session_carries_only_the_contract_fields() -> None:
    dumped = make_session().model_dump()

    assert set(dumped) == {
        "session_id",
        "attempt_id",
        "sources",
        "webcam",
        "screen",
        "ready",
        "partially_initialized",
        "failed_sources",
        "not_ready_sources",
    }
    assert set(dumped["webcam"]) == {
        "source",
        "status",
        "started_at",
        "ended_at",
        "media_type",
        "file_size_bytes",
        "outcome",
        "is_ready",
    }


def test_serialized_status_values_are_the_approved_strings() -> None:
    dumped = make_session().model_dump(mode="json")

    assert dumped["webcam"]["status"] == "Recording"
    assert dumped["webcam"]["source"] == "webcam"
    assert dumped["webcam"]["outcome"] == "Initialized"
    assert dumped["ready"] is True


def test_storage_reference_is_never_a_field_of_any_contract() -> None:
    for model in (
        RecordingInitializationRequest,
        RecordingSourceResult,
        RecordingSessionResponse,
    ):
        assert "storage_reference" not in model.model_fields
        assert "storage_provider" not in model.model_fields
        assert "credential" not in model.model_fields
        assert "token" not in model.model_fields


# ---------------------------------------------------------------------------
# F. The ORM remains the single source of truth
# ---------------------------------------------------------------------------


def test_status_contract_comes_from_the_orm_model() -> None:
    """The schema must not define a competing status vocabulary."""

    assert [status.value for status in RecordingStatus] == APPROVED_STATUSES
    assert RecordingSourceResult.model_fields["status"].annotation is RecordingStatus
    assert RecordingMetadata.__table__.c.status.type.enums == APPROVED_STATUSES
    constraint = next(
        constraint
        for constraint in RecordingMetadata.__table__.constraints
        if constraint.name == "ck_recording_metadata_status_allowed"
    )
    for value in APPROVED_STATUSES:
        assert f"'{value}'" in str(constraint.sqltext)


def test_schema_adds_no_recording_status_values() -> None:
    """No alias and no extra lifecycle value may appear in this module.

    The three-way outcome is a *projection* of the six approved statuses, not a
    second lifecycle. Two of its three names coincide with approved status names
    (``Pending`` and ``Failed``) because the projection is faithful; the point of
    this test is that it introduces no name the approved contract does not have,
    and that it is never usable as a recording status.
    """

    from app.schemas import recording_session

    assert not hasattr(recording_session, "RecordingStatusAlias")
    assert [
        member.value
        for member in recording_session.RecordingInitializationOutcome
    ] == ["Pending", "Initialized", "Failed"]
    assert set(RecordingInitializationOutcome) != set(RecordingStatus)
    # Every outcome name is either an approved status or the one projection-only
    # name, so nothing unapproved is introduced.
    for outcome in RecordingInitializationOutcome:
        assert outcome.value in APPROVED_STATUSES or outcome.value == "Initialized"
    # The projection is not a lifecycle: it cannot stand in for a recording status.
    with pytest.raises(ValueError):
        RecordingStatus(RecordingInitializationOutcome.INITIALIZED.value)


def test_source_values_match_the_orm_source_constraint() -> None:
    constraint = next(
        constraint
        for constraint in RecordingMetadata.__table__.constraints
        if constraint.name == "ck_recording_metadata_source_allowed"
    )
    sqltext = str(constraint.sqltext)

    for source in RecordingSource:
        assert f"'{source.value}'" in sqltext
    assert "microphone" not in sqltext


def test_schema_introduces_no_attempt_status() -> None:
    """A recording interruption must not create a recording-specific attempt status."""

    from app.models.assessment_attempt import AttemptStatus

    values = [status.value for status in AttemptStatus]
    assert values == [
        "Not Started",
        "In Progress",
        "Submitted",
        "Timed Out",
        "Interrupted",
        "Cancelled",
    ]
    assert "Recording Interrupted" not in values
    assert "Recording Failed" not in values


# ---------------------------------------------------------------------------
# G. Agreement with the Issue #112 readiness gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(RecordingStatus))
def test_per_source_readiness_agrees_with_the_startup_contract(
    status: RecordingStatus,
) -> None:
    """The two contracts must reach the same readiness conclusion per status."""

    ours = make_result("webcam", status).is_ready
    theirs = StartupSourceReadiness.from_recording_status(status).is_ready

    assert ours is theirs


def test_missing_source_is_not_ready_in_the_startup_contract() -> None:
    """A source with no row is ``Missing`` there and absent here, both unready."""

    assert StartupSourceReadiness.from_recording_status(None) is (
        StartupSourceReadiness.MISSING
    )
    assert StartupSourceReadiness.MISSING.is_ready is False


@pytest.mark.parametrize(
    "webcam,screen",
    [
        (RecordingStatus.RECORDING, RecordingStatus.RECORDING),
        (RecordingStatus.RECORDING, RecordingStatus.FAILED),
        (RecordingStatus.FAILED, RecordingStatus.RECORDING),
        (RecordingStatus.PENDING, RecordingStatus.PENDING),
        (RecordingStatus.INTERRUPTED, RecordingStatus.COMPLETED),
        (RecordingStatus.COMPLETED, RecordingStatus.COMPLETED),
        (RecordingStatus.STARTING, RecordingStatus.RECORDING),
    ],
)
def test_session_readiness_agrees_with_the_startup_input(
    webcam: RecordingStatus, screen: RecordingStatus
) -> None:
    """``ready`` here equals ``StartupInput.all_sources_ready`` there.

    This is what lets the two modules stay decoupled: the agreement is proven by
    test rather than enforced by an import.
    """

    session = make_session(webcam, screen)
    startup_input = StartupInput(
        attempt_id=7,
        webcam_readiness=StartupSourceReadiness.from_recording_status(webcam),
        screen_readiness=StartupSourceReadiness.from_recording_status(screen),
    )

    assert session.ready is startup_input.all_sources_ready
    assert session.not_ready_sources == startup_input.not_ready_sources


def test_recording_session_module_does_not_import_the_startup_contract() -> None:
    """The recording domain must not depend on the startup contract."""

    from app.schemas import recording_session

    source = recording_session.__dict__
    imported = {
        name
        for name in source
        if not name.startswith("__")
    }
    assert "assessment_startup_orchestration" not in imported
    assert "StartupInput" not in imported
    assert "StartupSourceReadiness" not in imported


def test_session_attempt_id_matches_the_startup_input_attempt_id() -> None:
    session = make_session()
    startup_input = StartupInput(
        attempt_id=session.attempt_id,
        webcam_readiness=StartupSourceReadiness.RECORDING,
        screen_readiness=StartupSourceReadiness.RECORDING,
    )

    assert startup_input.attempt_id == session.attempt_id


def test_session_id_is_a_logical_identifier_only() -> None:
    """The session id is not persisted, so the ORM has no session entity."""

    assert "session_id" not in RecordingMetadata.__table__.c
    assert "recording_session" not in RecordingMetadata.metadata.tables
    assert "session_id" in RecordingSessionResponse.model_fields
    assert "session_id" in RecordingInitializationRequest.model_fields


def test_two_sessions_for_one_attempt_share_the_attempt_but_not_the_session() -> None:
    """One attempt has one row per source; the session id only correlates a call."""

    other = uuid4()
    first = make_session()
    second = RecordingSessionResponse(
        session_id=other,
        attempt_id=first.attempt_id,
        sources=(make_result("webcam"), make_result("screen")),
    )

    assert first.attempt_id == second.attempt_id
    assert first.session_id != second.session_id
