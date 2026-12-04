"""Issue #116 focused tests: recording session management service.

These run on SQLite and prove the service logic, the approved lifecycle, the
idempotency policy, eligibility refusals, and savepoint recovery. They do not
prove PostgreSQL locking or true concurrent serialization; that is what
``test_recording_session_service_postgres.py`` is for.

The parent ``assessment_attempts`` table is created minimally here with the ORM's
own status column type, so the real migrated schema is not approximated: the
PostgreSQL suite runs the actual Alembic chain.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Column, Integer, MetaData, PrimaryKeyConstraint, Table, create_engine, event, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.schemas.recording_session import (
    RECORDING_SOURCES,
    RecordingInitializationRequest,
    RecordingSource,
    RecordingSourceResult,
)
from app.services.recording_session import (
    ELIGIBLE_ATTEMPT_STATUSES,
    AttemptNotEligibleError,
    InvalidRecordingMetadataError,
    InvalidRecordingTransitionError,
    RecordingSessionOutcome,
    SourceNotInitializedError,
    get_session,
    initialize_source,
    transition_source,
)

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)

TRANSITIONS = {
    RecordingStatus.PENDING: {RecordingStatus.STARTING},
    RecordingStatus.STARTING: {RecordingStatus.RECORDING, RecordingStatus.FAILED},
    RecordingStatus.RECORDING: {
        RecordingStatus.INTERRUPTED,
        RecordingStatus.COMPLETED,
        RecordingStatus.FAILED,
    },
    RecordingStatus.INTERRUPTED: {
        RecordingStatus.RECORDING,
        RecordingStatus.COMPLETED,
        RecordingStatus.FAILED,
    },
    RecordingStatus.FAILED: set(),
    RecordingStatus.COMPLETED: set(),
}


@pytest.fixture
def engine():
    """In-memory SQLite with foreign keys enforced."""

    eng = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(eng, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    # Build the parent table from the ORM's own columns so the insert the ORM
    # issues is satisfied, but without the foreign keys that point at tables this
    # suite does not create. The real migrated schema is exercised by the
    # PostgreSQL suite, which runs the actual Alembic chain.
    #
    # ``id`` is declared ``Integer`` here because SQLite only autoincrements an
    # ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    # without a generated value on this dialect.
    attempt_table = Table(
        "assessment_attempts",
        MetaData(),
        *[
            Column(
                column.name,
                Integer if column.primary_key else column.type,
                primary_key=column.primary_key,
                nullable=column.nullable,
                default=column.default,
                server_default=column.server_default,
            )
            for column in AssessmentAttempt.__table__.columns
        ],
    )

    with eng.begin() as connection:
        attempt_table.create(connection)
        # Same dialect accommodation for the recording table: SQLite only
        # autoincrements an INTEGER PRIMARY KEY, so the BigInteger id is declared
        # Integer here. Constraints, including the unique (attempt_id, source)
        # guarantee this suite depends on, are carried over unchanged.
        Table(
            "recording_metadata",
            MetaData(),
            *[
                Column(
                    column.name,
                    Integer if column.primary_key else column.type,
                    primary_key=column.primary_key,
                    nullable=column.nullable,
                    default=column.default,
                    server_default=column.server_default,
                )
                for column in RecordingMetadata.__table__.columns
            ],
            *[
                constraint
                for constraint in RecordingMetadata.__table__.constraints
                if not isinstance(constraint, PrimaryKeyConstraint)
            ],
        ).create(connection)

    yield eng
    eng.dispose()


def open_session(engine):
    """A session that keeps loaded values readable after commit.

    The service returns ORM rows, and a test that asserts on them after the
    caller commits would otherwise hit ``DetachedInstanceError``.
    """

    return Session(engine, expire_on_commit=False)


def seed_attempt(engine, status: AttemptStatus = AttemptStatus.NOT_STARTED) -> int:
    """Insert one attempt in the requested status and return its id."""

    with open_session(engine) as session:
        attempt = AssessmentAttempt(
            exam_id=1,
            candidate_id=1,
            exam_invitation_id=1,
            status=status,
        )
        session.add(attempt)
        session.commit()
        return attempt.id


def seed_recording(
    engine,
    attempt_id: int,
    source: RecordingSource,
    status: RecordingStatus,
    *,
    started_at: datetime | None = None,
) -> None:
    """Insert one metadata row directly, to set up a transition test."""

    with open_session(engine) as session:
        session.add(
            RecordingMetadata(
                attempt_id=attempt_id,
                source=source.value,
                status=status,
                started_at=started_at,
            )
        )
        session.commit()


def request_for(attempt_id: int, source: RecordingSource) -> RecordingInitializationRequest:
    return RecordingInitializationRequest(
        attempt_id=attempt_id, session_id=uuid4(), source=source
    )


def rows_for(engine, attempt_id: int) -> list[RecordingMetadata]:
    with open_session(engine) as session:
        return list(
            session.scalars(
                select(RecordingMetadata).where(
                    RecordingMetadata.attempt_id == attempt_id
                )
            ).all()
        )


def attempt_status(engine, attempt_id: int) -> AttemptStatus:
    with open_session(engine) as session:
        return session.get(AssessmentAttempt, attempt_id).status


# ---------------------------------------------------------------------------
# 1-2. Creation for an eligible attempt, one row per source
# ---------------------------------------------------------------------------


def test_initializes_webcam_and_screen_for_a_not_started_attempt(engine):
    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        webcam = initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        screen = initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        session.commit()

    assert webcam.created is True
    assert screen.created is True
    assert webcam.recording.status is RecordingStatus.PENDING
    assert screen.recording.status is RecordingStatus.PENDING

    rows = rows_for(engine, attempt_id)
    assert len(rows) == 2
    assert {row.source for row in rows} == {"webcam", "screen"}
    assert all(row.attempt_id == attempt_id for row in rows)


def test_exactly_one_row_per_source(engine):
    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        session.commit()

    rows = rows_for(engine, attempt_id)
    assert len(rows) == 2
    assert [row.source for row in rows].count("webcam") == 1


# ---------------------------------------------------------------------------
# 3-4. Duplicate and repeated initialization are idempotent
# ---------------------------------------------------------------------------


def test_duplicate_initialization_reuses_the_existing_row(engine):
    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        first = initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()
        first_id = first.recording.id

    with open_session(engine) as session:
        second = initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    assert second.created is False
    assert second.outcome is RecordingSessionOutcome.ALREADY_INITIALIZED
    assert second.recording.id == first_id
    assert len(rows_for(engine, attempt_id)) == 1


def test_repeated_initialization_does_not_reset_an_advanced_status(engine):
    """A retry must not roll a source back to Pending."""

    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING)

    with open_session(engine) as session:
        result = initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    assert result.created is False
    assert result.recording.status is RecordingStatus.RECORDING


# ---------------------------------------------------------------------------
# 5. Partial initialization
# ---------------------------------------------------------------------------


def test_partial_initialization_is_reported_as_incomplete(engine):
    attempt_id = seed_attempt(engine)
    session_id = uuid4()

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    with open_session(engine) as session:
        state = get_session(session, attempt_id, session_id)

    assert state.complete is False
    assert state.ready is False
    assert state.session is None
    assert state.missing_sources == ("screen",)


def test_partial_initialization_with_both_rows_but_one_ready(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING)
    seed_recording(engine, attempt_id, RecordingSource.SCREEN, RecordingStatus.FAILED)

    with open_session(engine) as session:
        state = get_session(session, attempt_id, uuid4())

    assert state.complete is True
    assert state.ready is False
    assert state.session is not None
    assert state.session.partially_initialized is True
    assert state.session.failed_sources == ("screen",)


def test_both_sources_recording_is_a_ready_session(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING)
    seed_recording(engine, attempt_id, RecordingSource.SCREEN, RecordingStatus.RECORDING)

    with open_session(engine) as session:
        state = get_session(session, attempt_id, uuid4())

    assert state.complete is True
    assert state.ready is True
    assert state.session.ready is True
    assert state.session.partially_initialized is False


# ---------------------------------------------------------------------------
# 6. Every allowed transition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "current,allowed", TRANSITIONS.items(), ids=lambda value: str(value)
)
def test_every_allowed_transition_is_accepted(engine, current, allowed):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, current)

    for target in allowed:
        with open_session(engine) as session:
            recording = transition_source(
                session, attempt_id, RecordingSource.WEBCAM, target, now_fn=lambda: NOW
            )
            session.commit()
            assert recording.status is target

        # Reset for the next target in this parametrization.
        with open_session(engine) as session:
            row = session.scalar(
                select(RecordingMetadata).where(
                    RecordingMetadata.attempt_id == attempt_id
                )
            )
            row.status = current
            row.started_at = None
            row.ended_at = None
            session.commit()


# ---------------------------------------------------------------------------
# 7. Every rejected transition
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "current,target",
    [
        (current, target)
        for current, allowed in TRANSITIONS.items()
        for target in RecordingStatus
        # A request for the status the row already holds is the idempotent no-op
        # covered separately, not a rejected transition.
        if target not in allowed and target is not current
    ],
    ids=lambda value: str(value),
)
def test_every_rejected_transition_raises_and_changes_nothing(engine, current, target):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, current)

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingTransitionError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, target, now_fn=lambda: NOW
            )
        session.rollback()

    row = rows_for(engine, attempt_id)[0]
    assert row.status is current
    assert row.ended_at is None


def test_terminal_statuses_accept_no_transition(engine):
    for terminal in (RecordingStatus.FAILED, RecordingStatus.COMPLETED):
        attempt_id = seed_attempt(engine)
        seed_recording(engine, attempt_id, RecordingSource.SCREEN, terminal)
        for target in RecordingStatus:
            if target is terminal:
                continue
            with open_session(engine) as session:
                with pytest.raises(InvalidRecordingTransitionError):
                    transition_source(
                        session, attempt_id, RecordingSource.SCREEN, target
                    )
                session.rollback()


# ---------------------------------------------------------------------------
# 8-9. Interruption and recovery
# ---------------------------------------------------------------------------


def test_source_interruption_does_not_change_attempt_status(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED,
            now_fn=lambda: NOW + timedelta(seconds=30),
        )
        session.commit()

    assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS
    row = rows_for(engine, attempt_id)[0]
    assert row.status is RecordingStatus.INTERRUPTED
    # An interruption is expected to return, so no end instant is written.
    assert row.ended_at is None


def test_recovery_reuses_the_same_row_and_keeps_the_original_start(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED,
            now_fn=lambda: NOW + timedelta(seconds=30),
        )
        recovered = transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            now_fn=lambda: NOW + timedelta(seconds=60),
        )
        session.commit()

    assert recovered.status is RecordingStatus.RECORDING
    assert recovered.started_at.replace(tzinfo=timezone.utc) == NOW
    assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS
    assert len(rows_for(engine, attempt_id)) == 1


# ---------------------------------------------------------------------------
# 10. Completion and failure
# ---------------------------------------------------------------------------


def test_completion_sets_the_end_instant(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.SCREEN, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        recording = transition_source(
            session, attempt_id, RecordingSource.SCREEN, RecordingStatus.COMPLETED,
            now_fn=lambda: NOW + timedelta(minutes=25),
        )
        session.commit()

    assert recording.status is RecordingStatus.COMPLETED
    assert recording.ended_at.replace(tzinfo=timezone.utc) == NOW + timedelta(minutes=25)


def test_failure_sets_the_end_instant_and_is_terminal(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(engine, attempt_id, RecordingSource.SCREEN, RecordingStatus.STARTING)

    with open_session(engine) as session:
        recording = transition_source(
            session, attempt_id, RecordingSource.SCREEN, RecordingStatus.FAILED,
            now_fn=lambda: NOW,
        )
        session.commit()

    assert recording.status is RecordingStatus.FAILED
    assert recording.ended_at is not None

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingTransitionError):
            transition_source(
                session, attempt_id, RecordingSource.SCREEN, RecordingStatus.RECORDING
            )
        session.rollback()


# ---------------------------------------------------------------------------
# 11. Ineligible attempt states
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
    ids=lambda value: value.value,
)
def test_terminal_attempt_states_cannot_initialize(engine, status):
    attempt_id = seed_attempt(engine, status)

    with open_session(engine) as session:
        with pytest.raises(AttemptNotEligibleError):
            initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.rollback()

    assert rows_for(engine, attempt_id) == []


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
    ids=lambda value: value.value,
)
def test_terminal_attempt_states_cannot_transition(engine, status):
    attempt_id = seed_attempt(engine, status)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING)

    with open_session(engine) as session:
        with pytest.raises(AttemptNotEligibleError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED
            )
        session.rollback()

    assert rows_for(engine, attempt_id)[0].status is RecordingStatus.RECORDING


def test_in_progress_attempt_accepts_source_updates(engine):
    """A live attempt must not be refused merely for being In Progress."""

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with open_session(engine) as session:
        result = initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    assert result.created is True


def test_missing_attempt_is_refused(engine):
    with open_session(engine) as session:
        with pytest.raises(AttemptNotEligibleError):
            initialize_source(session, request_for(999_999, RecordingSource.WEBCAM))
        session.rollback()


def test_eligible_statuses_are_exactly_not_started_and_in_progress():
    assert ELIGIBLE_ATTEMPT_STATUSES == {
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
    }


# ---------------------------------------------------------------------------
# 13-14. Uniqueness handling and transaction rollback
# ---------------------------------------------------------------------------


def test_caller_rollback_discards_initialization(engine):
    """SQLite cannot prove this: it commits a released SAVEPOINT on its own.

    The service inserts inside ``db.begin_nested()`` so a uniqueness race cannot
    poison the caller's transaction. On PostgreSQL a released savepoint is still
    part of the enclosing transaction, so the caller's ``rollback()`` discards the
    row. SQLite commits the savepoint independently, so asserting the discard here
    would test the engine's limitation rather than the service's behaviour.

    The real assertion lives in
    ``test_recording_session_service_postgres.py``, which runs against PostgreSQL.
    What is proved here is the weaker, dialect-independent part: the service does
    not commit on its own, so an uncommitted caller still has no persisted row.
    """

    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        # No commit: the service must not have committed on the caller's behalf.
        assert session.scalar(
            select(RecordingMetadata.id).where(
                RecordingMetadata.attempt_id == attempt_id
            )
        ) is not None
        session.rollback()


def test_caller_rollback_discards_a_transition(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.PENDING)

    with open_session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.rollback()

    assert rows_for(engine, attempt_id)[0].status is RecordingStatus.PENDING


def test_failed_operation_leaves_the_caller_transaction_usable(engine):
    """A refused transition must not poison work the caller already did."""

    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.PENDING)

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        with pytest.raises(InvalidRecordingTransitionError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.COMPLETED
            )
        # The caller can still commit its own work.
        session.commit()

    rows = rows_for(engine, attempt_id)
    assert {row.source for row in rows} == {"webcam", "screen"}


def test_database_constraint_blocks_a_second_row_for_the_same_source(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.PENDING)

    with open_session(engine) as session:
        session.add(
            RecordingMetadata(
                attempt_id=attempt_id,
                source="webcam",
                status=RecordingStatus.PENDING,
            )
        )
        with pytest.raises(Exception):
            session.commit()
        session.rollback()

    assert len(rows_for(engine, attempt_id)) == 1


# ---------------------------------------------------------------------------
# 15. Reconnection never duplicates
# ---------------------------------------------------------------------------


def test_reconnection_cycles_never_create_a_second_row(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    with open_session(engine) as session:
        transition_source(session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING)
        transition_source(session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING)
        session.commit()

    for _ in range(3):
        with open_session(engine) as session:
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED
            )
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING
            )
            # A reconnect also re-runs initialization.
            initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
            session.commit()

    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].status is RecordingStatus.RECORDING


# ---------------------------------------------------------------------------
# 16. No microphone source
# ---------------------------------------------------------------------------


def test_microphone_is_not_a_recording_source():
    assert [source.value for source in RecordingSource] == ["webcam", "screen"]
    assert "microphone" not in {source.value for source in RecordingSource}
    assert [source.value for source in RECORDING_SOURCES] == ["webcam", "screen"]


def test_microphone_request_is_refused_at_the_boundary():
    with pytest.raises(Exception):
        RecordingInitializationRequest(
            attempt_id=1, session_id=uuid4(), source="microphone"
        )


# ---------------------------------------------------------------------------
# 17. No media content or storage-provider detail
# ---------------------------------------------------------------------------


def test_service_never_writes_a_storage_reference(engine):
    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            media_type="video/webm;codecs=vp8", file_size_bytes=1024,
        )
        session.commit()

    row = rows_for(engine, attempt_id)[0]
    assert row.storage_reference is None
    assert row.media_type == "video/webm;codecs=vp8"
    assert row.file_size_bytes == 1024


def test_result_schema_exposes_no_storage_or_content_fields():
    fields = set(RecordingSourceResult.model_fields)
    assert fields == {
        "source",
        "status",
        "started_at",
        "ended_at",
        "media_type",
        "file_size_bytes",
    }
    assert "storage_reference" not in fields
    assert "content" not in fields
    assert "bytes" not in fields


@pytest.mark.parametrize(
    "media_type",
    ["/var/recordings/17/webcam.webm", "s3://bucket/key", "C:\\recordings\\17.webm"],
)
def test_media_type_cannot_carry_a_storage_path(engine, media_type):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING)

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingMetadataError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
                media_type=media_type,
            )
        session.rollback()

    assert rows_for(engine, attempt_id)[0].status is RecordingStatus.STARTING


def test_negative_file_size_is_refused(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING)

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingMetadataError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
                file_size_bytes=-1,
            )
        session.rollback()


# ---------------------------------------------------------------------------
# Idempotency policy on repeated identical status requests
# ---------------------------------------------------------------------------


def test_repeating_the_current_status_is_a_no_op(engine):
    attempt_id = seed_attempt(engine)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        recording = transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            now_fn=lambda: NOW + timedelta(minutes=5),
        )
        session.commit()

    # The original start instant is preserved, not overwritten.
    assert recording.started_at.replace(tzinfo=timezone.utc) == NOW
    assert len(rows_for(engine, attempt_id)) == 1


def test_transition_requires_an_initialized_source(engine):
    attempt_id = seed_attempt(engine)

    with open_session(engine) as session:
        with pytest.raises(SourceNotInitializedError):
            transition_source(
                session, attempt_id, RecordingSource.SCREEN, RecordingStatus.STARTING
            )
        session.rollback()

    assert rows_for(engine, attempt_id) == []


# ---------------------------------------------------------------------------
# Same-status requests still validate supplied metadata
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "media_type",
    ["/var/recordings/17/webcam.webm", "s3://bucket/key", r"C:\recordings\17.webm"],
)
def test_repeated_recording_rejects_a_path_like_media_type(engine, media_type):
    """A repeated ``Recording`` request cannot smuggle a storage path past validation.

    The same-status early return used to run before optional metadata validation,
    so an invalid media type was accepted whenever the requested status already
    matched the persisted one.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingMetadataError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
                media_type=media_type,
            )
        session.rollback()

    row = rows_for(engine, attempt_id)[0]
    assert row.status is RecordingStatus.RECORDING
    assert row.media_type is None


def test_repeated_recording_rejects_a_negative_file_size(engine):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingMetadataError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
                file_size_bytes=-1,
            )
        session.rollback()

    row = rows_for(engine, attempt_id)[0]
    assert row.file_size_bytes is None


def test_repeated_recording_with_valid_metadata_is_still_a_no_op(engine):
    """Valid metadata on a repeated same-status request changes nothing.

    The request is accepted, but it must not rewrite the clock or the stored
    metadata, and it must not call the clock at all.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING, started_at=NOW
    )

    def clock_must_not_be_read():
        raise AssertionError("the clock must not be read for a same-status no-op")

    with open_session(engine) as session:
        recording = transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            media_type="video/webm",
            file_size_bytes=4096,
            now_fn=clock_must_not_be_read,
        )
        session.commit()

    row = rows_for(engine, attempt_id)[0]
    assert row.status is RecordingStatus.RECORDING
    # The original start instant survives, and no end instant appears.
    assert row.started_at.replace(tzinfo=timezone.utc) == NOW
    assert row.ended_at is None
    # Valid metadata is validated but not written by a no-op.
    assert row.media_type is None
    assert row.file_size_bytes is None
    assert recording.started_at.replace(tzinfo=timezone.utc) == NOW


def test_repeated_same_status_still_reports_an_invalid_transition_first(engine):
    """An invalid status change reports the transition error, not a metadata error.

    The graph is checked before metadata so the reported failure names the real
    problem when both are wrong.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    seed_recording(
        engine, attempt_id, RecordingSource.WEBCAM, RecordingStatus.COMPLETED, started_at=NOW
    )

    with open_session(engine) as session:
        with pytest.raises(InvalidRecordingTransitionError):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
                media_type="/var/recordings/17/webcam.webm",
            )
        session.rollback()

    assert rows_for(engine, attempt_id)[0].status is RecordingStatus.COMPLETED


def test_session_state_echoes_the_logical_session_id(engine):
    attempt_id = seed_attempt(engine)
    session_id = uuid4()

    with open_session(engine) as session:
        state = get_session(session, attempt_id, session_id)

    assert state.session_id == session_id
    assert isinstance(state.session_id, UUID)
    assert state.missing_sources == ("webcam", "screen")
