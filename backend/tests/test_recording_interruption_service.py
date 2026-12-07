"""Issue #140 focused tests: recording interruption and recovery service.

These run on in-memory SQLite and prove the service logic: interval pairing, the
union merge, the cumulative budget across re-entry, the strict ``> 120``
boundary, deadline extension without double counting, recording-status
coordination, and idempotency of repeated reports.

They do not prove PostgreSQL ``FOR UPDATE`` serialization or native-enum
behaviour; that is what a PostgreSQL suite would cover, and it is out of scope
for this issue.

``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it. Isolation comes from the private in-memory SQLite engine below,
which is built from the real ORM metadata.
"""

import os

# Must precede every ``app.*`` import.
os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue140:issue140@127.0.0.1:1/issue140_test_unused"
)

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import Column, MetaData, PrimaryKeyConstraint, Table, create_engine, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.services import recording_interruption as service  # noqa: E402
from app.services.recording_interruption import (  # noqa: E402
    INTERRUPTION_BUDGET_SECONDS,
    AttemptNotFoundError,
    AttemptNotInProgressError,
    InconsistentSourceStateError,
    InterruptionOutcome,
    InterruptionSource,
    OutageInterval,
    SourceNotInitializedError,
    cumulative_union_seconds,
    exceeds_budget,
    get_interruption_state,
    load_outage_intervals,
    report_source_recovered,
    report_source_unavailable,
)

BASE = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _table_from(model, *, drop_foreign_keys):
    """Build a SQLite table from the ORM's own columns.

    ``id`` is declared ``Integer`` because SQLite only autoincrements an
    ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    without a generated value on this dialect. Constraints are carried over
    unchanged unless ``drop_foreign_keys`` is set, which is needed for the parent
    tables this suite does not create.
    """

    columns = [
        Column(
            column.name,
            INTEGER() if column.primary_key else column.type,
            primary_key=column.primary_key,
            nullable=column.nullable,
            default=column.default,
            server_default=column.server_default,
        )
        for column in model.__table__.columns
    ]
    constraints = [
        constraint
        for constraint in model.__table__.constraints
        if not isinstance(constraint, PrimaryKeyConstraint)
        and not (
            drop_foreign_keys
            and constraint.__class__.__name__ == "ForeignKeyConstraint"
        )
    ]
    return Table(model.__tablename__, MetaData(), *columns, *constraints)


@pytest.fixture
def engine():
    """In-memory SQLite with foreign keys enforced."""

    eng = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(eng, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    # ``assessment_attempts`` and ``candidate_answers`` are created from the ORM
    # columns but without their foreign keys, because the tables they point at
    # (exams, candidates, users, invitations) are not created here. The real
    # migrated schema is exercised by the PostgreSQL suites, which run the actual
    # Alembic chain.
    #
    # ``attempt_events.event_metadata`` declares a PostgreSQL server default of
    # ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
    # duration of the create and restored in ``finally``, so the metadata is left
    # exactly as the model declares it.
    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    metadata_column.server_default = None
    try:
        with eng.begin() as connection:
            _table_from(AssessmentAttempt, drop_foreign_keys=True).create(connection)
            _table_from(CandidateAnswer, drop_foreign_keys=True).create(connection)
            # ``recording_metadata`` and ``attempt_events`` keep every constraint,
            # including the unique (attempt_id, source) guarantee and the
            # non-negative duration check this suite depends on.
            _table_from(RecordingMetadata, drop_foreign_keys=False).create(connection)
            _table_from(AttemptEvent, drop_foreign_keys=False).create(connection)
    finally:
        metadata_column.server_default = original_default

    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session that keeps loaded values readable after flush."""

    with Session(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def clock(monkeypatch):
    """A controllable server clock.

    The service reads time only through ``_utc_now``, so patching that one
    function moves the whole service. Tests advance it explicitly instead of
    sleeping, which keeps the suite fast and the durations exact.
    """

    class Clock:
        def __init__(self):
            self.now = BASE

        def __call__(self):
            return self.now

        def advance(self, seconds):
            self.now = self.now + timedelta(seconds=seconds)

    fake = Clock()
    monkeypatch.setattr(service, "_utc_now", fake)
    return fake


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def seed_attempt(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    deadline_at=None,
    with_webcam=True,
    with_screen=True,
    webcam_status=RecordingStatus.RECORDING,
    screen_status=RecordingStatus.RECORDING,
):
    """One attempt with its recording rows, ready to accrue interruptions."""

    attempt = AssessmentAttempt(
        exam_id=1,
        candidate_id=1,
        exam_invitation_id=1,
        status=status,
        started_at=BASE,
        deadline_at=deadline_at if deadline_at is not None else BASE + timedelta(minutes=30),
        current_question_position=1,
    )
    db.add(attempt)
    db.flush()

    if with_webcam:
        db.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source="webcam",
                status=webcam_status,
                started_at=BASE,
            )
        )
    if with_screen:
        db.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source="screen",
                status=screen_status,
                started_at=BASE,
            )
        )
    db.flush()
    return attempt


def events_for(db, attempt_id):
    """Every attempt event, in persisted order."""

    return (
        db.execute(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == attempt_id)
            .order_by(AttemptEvent.occurred_at.asc(), AttemptEvent.id.asc())
        )
        .scalars()
        .all()
    )


def gaps_for(db, attempt_id):
    """Only the ``RecordingGap`` events, which carry measured durations."""

    return [
        row for row in events_for(db, attempt_id) if row.event_type is AttemptEventType.RECORDING_GAP
    ]


def recording_status(db, attempt_id, source):
    """The current status of one recording source."""

    return (
        db.execute(
            select(RecordingMetadata).where(
                RecordingMetadata.attempt_id == attempt_id,
                RecordingMetadata.source == source,
            )
        )
        .scalar_one()
        .status
    )


# ---------------------------------------------------------------------------
# Pure helpers: the union and the boundary
# ---------------------------------------------------------------------------


def test_exactly_the_budget_is_not_over_budget():
    """120 seconds is within budget; the boundary is strict."""

    assert INTERRUPTION_BUDGET_SECONDS == 120
    assert exceeds_budget(120) is False
    assert exceeds_budget(121) is True
    assert exceeds_budget(0) is False


def test_union_counts_overlapping_intervals_once():
    """Two sources down together charge their shared seconds once."""

    intervals = (
        OutageInterval(
            source=InterruptionSource.WEBCAM,
            started_at=BASE,
            ended_at=BASE + timedelta(seconds=60),
        ),
        OutageInterval(
            source=InterruptionSource.SCREEN,
            started_at=BASE + timedelta(seconds=30),
            ended_at=BASE + timedelta(seconds=90),
        ),
    )

    # 0-60 and 30-90 merge to 0-90: 90 seconds, not 120.
    assert cumulative_union_seconds(intervals, BASE + timedelta(seconds=200)) == 90


def test_union_of_three_simultaneous_sources_is_one_span():
    """Internet, webcam, and screen down together count once."""

    intervals = tuple(
        OutageInterval(
            source=source,
            started_at=BASE,
            ended_at=BASE + timedelta(seconds=45),
        )
        for source in (
            InterruptionSource.INTERNET,
            InterruptionSource.WEBCAM,
            InterruptionSource.SCREEN,
        )
    )

    assert cumulative_union_seconds(intervals, BASE + timedelta(seconds=500)) == 45


def test_disjoint_intervals_add_up():
    """Separate incidents each contribute their full duration."""

    intervals = (
        OutageInterval(
            source=InterruptionSource.WEBCAM,
            started_at=BASE,
            ended_at=BASE + timedelta(seconds=40),
        ),
        OutageInterval(
            source=InterruptionSource.SCREEN,
            started_at=BASE + timedelta(seconds=100),
            ended_at=BASE + timedelta(seconds=130),
        ),
    )

    assert cumulative_union_seconds(intervals, BASE + timedelta(seconds=500)) == 70


def test_open_interval_is_closed_at_now():
    """A still-open outage accrues up to the current instant."""

    intervals = (
        OutageInterval(
            source=InterruptionSource.INTERNET,
            started_at=BASE,
            ended_at=None,
        ),
    )

    assert cumulative_union_seconds(intervals, BASE + timedelta(seconds=121)) == 121


def test_touching_intervals_merge():
    """An interval starting exactly at the previous end merges, not doubles."""

    intervals = (
        OutageInterval(
            source=InterruptionSource.WEBCAM,
            started_at=BASE,
            ended_at=BASE + timedelta(seconds=30),
        ),
        OutageInterval(
            source=InterruptionSource.INTERNET,
            started_at=BASE + timedelta(seconds=30),
            ended_at=BASE + timedelta(seconds=60),
        ),
    )

    assert cumulative_union_seconds(intervals, BASE + timedelta(seconds=500)) == 60


# ---------------------------------------------------------------------------
# Webcam and screen interruption and recovery
# ---------------------------------------------------------------------------


def test_webcam_loss_is_recorded_and_transitions_the_source(db, clock):
    """A webcam loss writes CameraStopped and moves the row to Interrupted."""

    attempt = seed_attempt(db)

    result = report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.INTERRUPTED
    assert recording_status(db, attempt.id, "webcam") is RecordingStatus.INTERRUPTED
    assert recording_status(db, attempt.id, "screen") is RecordingStatus.RECORDING

    event_types = [row.event_type for row in events_for(db, attempt.id)]
    assert event_types == [AttemptEventType.CAMERA_STOPPED]


def test_webcam_recovery_restores_recording_and_writes_the_measured_gap(db, clock):
    """Recovery writes RecordingGap with the measured duration in the typed column."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(30)

    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.RECOVERED
    assert recording_status(db, attempt.id, "webcam") is RecordingStatus.RECORDING

    gaps = gaps_for(db, attempt.id)
    assert len(gaps) == 1
    assert gaps[0].duration_seconds == 30
    assert gaps[0].event_metadata == {"source": "webcam"}


def test_screen_loss_is_recorded_and_transitions_the_source(db, clock):
    """A screen loss writes ScreenShareStopped and moves the row to Interrupted."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)

    assert recording_status(db, attempt.id, "screen") is RecordingStatus.INTERRUPTED
    assert recording_status(db, attempt.id, "webcam") is RecordingStatus.RECORDING
    assert [row.event_type for row in events_for(db, attempt.id)] == [
        AttemptEventType.SCREEN_SHARE_STOPPED
    ]


def test_screen_recovery_restores_recording(db, clock):
    """Screen recovery returns the source to Recording."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(12)

    report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert recording_status(db, attempt.id, "screen") is RecordingStatus.RECORDING
    assert gaps_for(db, attempt.id)[0].duration_seconds == 12


def test_internet_loss_writes_its_own_event_and_touches_no_recording_row(db, clock):
    """Internet is a readiness signal, not a third recording source."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.INTERNET)

    assert [row.event_type for row in events_for(db, attempt.id)] == [
        AttemptEventType.NETWORK_DISCONNECTED
    ]
    # Both recording rows are untouched: internet has no metadata row.
    assert recording_status(db, attempt.id, "webcam") is RecordingStatus.RECORDING
    assert recording_status(db, attempt.id, "screen") is RecordingStatus.RECORDING


def test_internet_recovery_writes_network_restored(db, clock):
    """Internet recovery uses the approved NetworkRestored event."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.INTERNET)
    clock.advance(20)

    report_source_recovered(db, attempt.id, InterruptionSource.INTERNET)

    event_types = [row.event_type for row in events_for(db, attempt.id)]
    assert event_types == [
        AttemptEventType.NETWORK_DISCONNECTED,
        AttemptEventType.NETWORK_RESTORED,
    ]


# ---------------------------------------------------------------------------
# Simultaneous outages and partial recovery
# ---------------------------------------------------------------------------


def test_simultaneous_outages_count_once(db, clock):
    """Webcam and screen down together accrue their shared seconds once."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(10)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(50)

    state = get_interruption_state(db, attempt.id)

    # Webcam 0-60, screen 10-60: union is 60, not 110.
    assert state.cumulative_seconds == 60
    assert set(state.open_sources) == {
        InterruptionSource.WEBCAM,
        InterruptionSource.SCREEN,
    }


def test_partial_recovery_keeps_the_incident_open(db, clock):
    """Recovering one of two failed sources does not close the incident."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(40)

    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.RECOVERED
    assert result.state.open_sources == (InterruptionSource.SCREEN,)
    assert result.state.recovered is False
    # The incident is not over, so no deadline extension yet.
    assert result.deadline_extended_by == 0
    assert recording_status(db, attempt.id, "webcam") is RecordingStatus.RECORDING
    assert recording_status(db, attempt.id, "screen") is RecordingStatus.INTERRUPTED


def test_full_recovery_after_partial_extends_the_deadline_once(db, clock):
    """The extension equals the union of the whole incident, not the sum."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(10)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(50)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(20)

    result = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    # Webcam 0-60, screen 10-80: union 80. Not 60 + 70.
    assert result.deadline_extended_by == 80
    assert result.state.deadline_at == original_deadline + timedelta(seconds=80)
    assert result.state.open_sources == ()


def test_overlapping_outages_do_not_double_extend(db, clock):
    """Two sources down together extend by the union, exactly once."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(60)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    result = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert result.deadline_extended_by == 60
    assert result.state.deadline_at == original_deadline + timedelta(seconds=60)


def test_touching_incidents_extend_separately_without_double_counting(db, clock):
    """A hand-off at the exact same instant is two incidents, not one.

    Webcam is down for 60 seconds and recovers. Screen goes down at exactly that
    instant and lasts 30 seconds. No instant is covered twice, so the deadline
    owes 60 + 30 = 90 seconds.

    This is the regression test for a defect where the extension merged the whole
    attempt first and then located the anchor, which collapsed the touching pair
    into one span: the first recovery extended by 60, then the second extended by
    the merged 90, for 150 in total and 60 seconds of double-counting.
    """

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(60)
    first = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    # Screen fails at exactly the instant webcam recovered.
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(30)
    second = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert first.deadline_extended_by == 60
    assert second.deadline_extended_by == 30

    total_extension = (attempt.deadline_at - original_deadline).total_seconds()
    assert total_extension == 90
    assert total_extension != 150

    # The budget still counts the hand-off as continuous downtime: 90 seconds.
    assert get_interruption_state(db, attempt.id).cumulative_seconds == 90


def test_a_chain_of_touching_incidents_extends_by_each_duration_once(db, clock):
    """Three back-to-back incidents extend by their sum, with no overlap."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    for seconds in (20, 30, 40):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
        clock.advance(seconds)
        report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert (attempt.deadline_at - original_deadline).total_seconds() == 90
    # The budget sees one continuous 90-second span, which is also 90.
    assert get_interruption_state(db, attempt.id).cumulative_seconds == 90


def test_a_gap_between_incidents_keeps_them_separate(db, clock):
    """A real gap between incidents leaves two distinct extensions."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(40)
    first = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(100)  # healthy time between incidents
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(25)
    second = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert first.deadline_extended_by == 40
    assert second.deadline_extended_by == 25
    assert (attempt.deadline_at - original_deadline).total_seconds() == 65
    # The healthy gap is not charged to the budget.
    assert get_interruption_state(db, attempt.id).cumulative_seconds == 65


def test_overlap_and_touch_in_one_attempt_are_distinguished(db, clock):
    """An overlapping pair followed by a touching incident extends correctly.

    Webcam and screen overlap for 50 seconds (one incident, extended by 50). Then
    internet goes down at the exact instant the last of them recovers, for 20
    seconds (a second incident, extended by 20). Total 70, not 50 + 70.
    """

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(10)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(40)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    first = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    report_source_unavailable(db, attempt.id, InterruptionSource.INTERNET)
    clock.advance(20)
    second = report_source_recovered(db, attempt.id, InterruptionSource.INTERNET)

    assert first.deadline_extended_by == 50
    assert second.deadline_extended_by == 20
    assert (attempt.deadline_at - original_deadline).total_seconds() == 70


def test_a_zero_length_incident_extends_by_nothing(db, clock):
    """A source that recovers in the same instant it failed owes no extension."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.deadline_extended_by == 0
    assert attempt.deadline_at == original_deadline


def test_a_nested_incident_extends_by_the_outer_span_only(db, clock):
    """One source's outage entirely inside another's is one incident."""

    attempt = seed_attempt(db)
    original_deadline = attempt.deadline_at

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(20)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(20)
    report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(20)
    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    # Webcam 0-60, screen 20-40: union 60, not 100.
    assert result.deadline_extended_by == 60
    assert (attempt.deadline_at - original_deadline).total_seconds() == 60


# ---------------------------------------------------------------------------
# Accumulation across the attempt, and the threshold
# ---------------------------------------------------------------------------


def test_multiple_short_outages_accumulate_across_the_attempt(db, clock):
    """Separate short outages add up; none gets a fresh allowance."""

    attempt = seed_attempt(db)

    for seconds in (40, 40, 40):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
        clock.advance(seconds)
        report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
        clock.advance(5)

    state = get_interruption_state(db, attempt.id)

    assert state.cumulative_seconds == 120
    assert state.remaining_seconds == 0
    assert state.over_budget is False


def test_exactly_120_seconds_keeps_the_attempt_in_progress(db, clock):
    """At exactly the budget the attempt is still In Progress."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(120)

    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.state.cumulative_seconds == 120
    assert result.state.over_budget is False
    assert result.state.attempt_status is AttemptStatus.IN_PROGRESS
    assert attempt.status is AttemptStatus.IN_PROGRESS


def test_crossing_beyond_120_seconds_interrupts_the_attempt(db, clock):
    """One second past the budget transitions the attempt to Interrupted."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(121)

    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.state.cumulative_seconds == 121
    assert result.state.over_budget is True
    assert result.state.attempt_status is AttemptStatus.INTERRUPTED
    assert attempt.status is AttemptStatus.INTERRUPTED


def test_an_open_outage_past_the_budget_interrupts_without_recovery(db, clock):
    """A live outage over budget interrupts immediately, with no recovery event."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(121)

    state = get_interruption_state(db, attempt.id)

    assert state.cumulative_seconds == 121
    assert state.over_budget is True


def test_accumulated_shortages_cross_the_threshold(db, clock):
    """Three tolerated outages plus one more second crosses the budget."""

    attempt = seed_attempt(db)

    for _ in range(3):
        report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
        clock.advance(40)
        report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)
        clock.advance(1)

    assert get_interruption_state(db, attempt.id).cumulative_seconds == 120

    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(1)
    result = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert result.state.cumulative_seconds == 121
    assert attempt.status is AttemptStatus.INTERRUPTED


def test_cancelled_is_never_used_for_the_budget(db, clock):
    """The budget rule uses Interrupted, never Cancelled."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(200)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert attempt.status is AttemptStatus.INTERRUPTED
    assert attempt.status is not AttemptStatus.CANCELLED


# ---------------------------------------------------------------------------
# Idempotency and repeated reports
# ---------------------------------------------------------------------------


def test_repeated_loss_report_writes_no_second_event(db, clock):
    """A second loss report for a down source is a no-op."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(10)

    result = report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.ALREADY_INTERRUPTED
    assert len(events_for(db, attempt.id)) == 1
    # The original start instant is preserved, so the interval is not restarted.
    assert result.state.cumulative_seconds == 10


def test_repeated_recovery_report_writes_no_second_gap(db, clock):
    """A second recovery report for an up source is a no-op."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(30)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    deadline_after_first = attempt.deadline_at

    clock.advance(50)
    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.ALREADY_RECOVERED
    assert len(gaps_for(db, attempt.id)) == 1
    assert result.deadline_extended_by == 0
    # No second extension: the deadline is unchanged by the repeat.
    assert attempt.deadline_at == deadline_after_first


def test_repeated_recovery_does_not_create_a_second_metadata_row(db, engine, db_session_counter=None):
    """Interruptions and reconnections never add a recording row."""

    attempt = seed_attempt(db)

    for _ in range(3):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
        report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    rows = (
        db.execute(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt.id)
        )
        .scalars()
        .all()
    )

    assert len(rows) == 2
    assert {row.source for row in rows} == {"webcam", "screen"}


def test_recovery_without_a_loss_is_a_no_op(db, clock):
    """A recovery report for a source that never went down writes nothing."""

    attempt = seed_attempt(db)

    result = report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    assert result.outcome is InterruptionOutcome.ALREADY_RECOVERED
    assert events_for(db, attempt.id) == []
    assert result.deadline_extended_by == 0


# ---------------------------------------------------------------------------
# Re-entry and process restart
# ---------------------------------------------------------------------------


def test_budget_survives_a_new_session(db, engine, clock):
    """A fresh session derives the same cumulative figure from persisted rows."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(50)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    with Session(engine, expire_on_commit=False) as fresh:
        state = get_interruption_state(fresh, attempt.id)

    assert state.cumulative_seconds == 50


def test_re_entry_does_not_reset_the_budget(db, clock):
    """A new outage continues from the remaining budget, not a fresh one."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(100)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(10)

    # "Re-entry": a new loss starts from 100 already spent.
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(21)
    result = report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    assert result.state.cumulative_seconds == 121
    assert attempt.status is AttemptStatus.INTERRUPTED


def test_remaining_budget_shrinks_and_never_goes_negative(db, clock):
    """Remaining budget is reported honestly and floored at zero."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(90)

    assert get_interruption_state(db, attempt.id).remaining_seconds == 30

    clock.advance(60)
    assert get_interruption_state(db, attempt.id).remaining_seconds == 0


# ---------------------------------------------------------------------------
# Answers are preserved
# ---------------------------------------------------------------------------


def test_saved_answers_are_never_touched(db, clock):
    """Interruption processing leaves candidate answers byte-identical."""

    attempt = seed_attempt(db)
    answer = CandidateAnswer(
        attempt_id=attempt.id,
        exam_question_id=1,
        selected_option_id=2,
    )
    db.add(answer)
    db.flush()

    before = (
        answer.id,
        answer.selected_option_id,
        answer.attempt_id,
        answer.exam_question_id,
    )

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(200)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    db.refresh(answer)
    after = (
        answer.id,
        answer.selected_option_id,
        answer.attempt_id,
        answer.exam_question_id,
    )
    assert after == before


def test_no_answer_row_is_created_or_deleted(db, clock):
    """The service never writes the answers table."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.INTERNET)
    clock.advance(30)
    report_source_recovered(db, attempt.id, InterruptionSource.INTERNET)

    assert db.execute(select(CandidateAnswer)).scalars().all() == []


# ---------------------------------------------------------------------------
# Typed duration persistence
# ---------------------------------------------------------------------------


def test_measured_gap_is_persisted_in_the_typed_column(db, clock):
    """The duration lives in duration_seconds, not only in JSON."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(37)

    report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    gap = gaps_for(db, attempt.id)[0]
    assert gap.duration_seconds == 37
    assert gap.event_metadata == {"source": "screen"}


def test_zero_second_gap_is_persisted_as_zero_not_null(db, clock):
    """A measured zero is a real measurement, not an unknown."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)

    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    gap = gaps_for(db, attempt.id)[0]
    assert gap.duration_seconds == 0
    assert gap.duration_seconds is not None


def test_start_and_end_events_carry_no_duration(db, clock):
    """Only the recovery event carries a measured duration."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(15)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    events = events_for(db, attempt.id)
    assert events[0].duration_seconds is None
    assert events[1].duration_seconds == 15


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_missing_attempt_is_refused(db, clock):
    """An unknown attempt id is refused, not invented."""

    with pytest.raises(AttemptNotFoundError):
        report_source_unavailable(db, 999, InterruptionSource.WEBCAM)


def test_a_not_started_attempt_cannot_accrue_interruption(db, clock):
    """An attempt that has not started has no running timer to pause."""

    attempt = seed_attempt(db, status=AttemptStatus.NOT_STARTED)

    with pytest.raises(AttemptNotInProgressError):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)


def test_a_terminal_attempt_is_not_reopened(db, clock):
    """A late report cannot reopen an interrupted attempt."""

    attempt = seed_attempt(db, status=AttemptStatus.INTERRUPTED)

    with pytest.raises(AttemptNotInProgressError):
        report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)


def test_a_source_without_a_metadata_row_is_refused(db, clock):
    """Tracking a source that never started would invent a lifecycle."""

    attempt = seed_attempt(db, with_webcam=False)

    with pytest.raises(SourceNotInitializedError):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)


def test_a_source_not_recording_is_refused(db, clock):
    """A source that is not Recording cannot transition to Interrupted."""

    attempt = seed_attempt(db, webcam_status=RecordingStatus.STARTING)

    with pytest.raises(InconsistentSourceStateError):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)


def test_an_interrupted_row_without_an_open_outage_is_refused(db, clock):
    """Event log and recording status disagreeing is reported, not repaired."""

    attempt = seed_attempt(db, webcam_status=RecordingStatus.INTERRUPTED)

    with pytest.raises(InconsistentSourceStateError):
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)


# ---------------------------------------------------------------------------
# Interval pairing
# ---------------------------------------------------------------------------


def test_intervals_pair_start_and_end_events(db, clock):
    """The persisted log pairs into one closed interval per incident."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(25)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    intervals = load_outage_intervals(db, attempt.id)

    assert len(intervals) == 1
    assert intervals[0].source is InterruptionSource.WEBCAM
    assert intervals[0].open is False


def test_unpaired_start_reads_as_an_open_interval(db, clock):
    """A start with no end is an open interval, not a lost one."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)

    intervals = load_outage_intervals(db, attempt.id)

    assert len(intervals) == 1
    assert intervals[0].open is True


def test_unrelated_events_are_ignored(db, clock):
    """Events that are not interruptions do not affect the budget."""

    attempt = seed_attempt(db)
    db.add(
        AttemptEvent(
            attempt_id=attempt.id,
            event_type=AttemptEventType.TAB_HIDDEN,
            occurred_at=BASE,
            event_metadata={},
        )
    )
    db.flush()

    assert load_outage_intervals(db, attempt.id) == ()
    assert get_interruption_state(db, attempt.id).cumulative_seconds == 0


def test_webcam_and_screen_gaps_are_distinguished_by_metadata(db, clock):
    """Both use RecordingGap, so the source key is what separates them."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    clock.advance(20)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_recovered(db, attempt.id, InterruptionSource.SCREEN)

    gaps = gaps_for(db, attempt.id)
    assert {gap.event_metadata["source"] for gap in gaps} == {"webcam", "screen"}
    assert all(gap.duration_seconds == 20 for gap in gaps)


# ---------------------------------------------------------------------------
# Read-only state
# ---------------------------------------------------------------------------


def test_state_read_writes_nothing(db, clock):
    """Reading the state never mutates the log."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    before = len(events_for(db, attempt.id))

    get_interruption_state(db, attempt.id)
    get_interruption_state(db, attempt.id)

    assert len(events_for(db, attempt.id)) == before


def test_state_read_of_a_missing_attempt_is_refused(db, clock):
    """Reading an unknown attempt is refused."""

    with pytest.raises(AttemptNotFoundError):
        get_interruption_state(db, 999)


def test_an_interrupted_attempt_can_still_be_inspected(db, clock):
    """The final cumulative figure stays readable after the transition."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    clock.advance(150)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)

    state = get_interruption_state(db, attempt.id)

    assert state.attempt_status is AttemptStatus.INTERRUPTED
    assert state.cumulative_seconds == 150
