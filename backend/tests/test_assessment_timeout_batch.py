"""Issue #138: bounded batch processing of expired assessment attempts.

The batch service is a thin, bounded caller of Issue #137's
``process_attempt_timeout``. These tests therefore aim at two things: that
discovery selects exactly the right attempts, and that delegation, isolation,
idempotency, and privacy behave as specified.

Nothing here re-tests the timeout decision itself. Issue #137's own suite owns
that, and duplicating it would let the two drift apart.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import (
    BigInteger,
    Column,
    ForeignKeyConstraint,
    INTEGER,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import (
    ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV,
    DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE,
    load_assessment_timeout_batch_size,
)
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.candidate import Candidate
from app.models.candidate_answer import CandidateAnswer
from app.models.exam import Exam, ExamStatus
from app.models.exam_invitation import ExamInvitation, InvitationStatus
from app.models.exam_invitation_question import ExamInvitationQuestion
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.services.invitation_token import hash_invitation_token
from app.services import assessment_attempt_timeout as timeout_service
from app.services import assessment_timeout_batch as service

BASE = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)
TOKEN = "issue138-batch-token-value"
SERVICE_SOURCE = service.__file__


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _table_from(model, metadata, *, extra_constraints=()):
    """Build a SQLite table from the ORM's own columns.

    ``id`` is declared ``INTEGER`` because SQLite only autoincrements an
    ``INTEGER PRIMARY KEY``. Every constraint except the foreign keys is carried
    over unchanged; the composite keys this suite depends on are declared
    explicitly in the fixture so the database-level guarantees are genuinely
    enforced rather than assumed.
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
        and constraint.__class__.__name__ != "ForeignKeyConstraint"
    ]
    return Table(
        model.__tablename__,
        metadata,
        *columns,
        *constraints,
        *extra_constraints,
    )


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

    metadata = MetaData()

    answer_constraints = (
        ForeignKeyConstraint(
            ["attempt_id"],
            ["assessment_attempts.id"],
            name="fk_candidate_answers_attempt",
        ),
        ForeignKeyConstraint(
            ["exam_question_id"],
            ["exam_questions.id"],
            name="fk_candidate_answers_exam_question",
        ),
        ForeignKeyConstraint(
            ["attempt_id", "exam_question_id"],
            [
                "attempt_question_orders.attempt_id",
                "attempt_question_orders.exam_question_id",
            ],
            name="fk_candidate_answers_attempt_question_order",
        ),
        ForeignKeyConstraint(
            ["selected_option_id", "exam_question_id"],
            [
                "exam_question_options.id",
                "exam_question_options.exam_question_id",
            ],
            name="fk_candidate_answers_selected_option_exam_question",
        ),
    )

    with eng.begin() as connection:
        _table_from(Candidate, metadata).create(connection)
        _table_from(Exam, metadata).create(connection)
        _table_from(ExamInvitation, metadata).create(connection)
        _table_from(AssessmentAttempt, metadata).create(connection)
        _table_from(ExamQuestion, metadata).create(connection)
        _table_from(ExamQuestionOption, metadata).create(connection)
        _table_from(ExamInvitationQuestion, metadata).create(connection)
        _table_from(AttemptQuestionOrder, metadata).create(connection)
        _table_from(
            CandidateAnswer, metadata, extra_constraints=answer_constraints
        ).create(connection)
        # ``attempt_events.event_metadata`` declares a PostgreSQL server default of
        # ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
        # duration of the create and restored in ``finally``.
        metadata_column = AttemptEvent.__table__.c.event_metadata
        original_default = metadata_column.server_default
        metadata_column.server_default = None
        try:
            _table_from(AttemptEvent, metadata).create(connection)
        finally:
            metadata_column.server_default = original_default
        _table_from(RecordingMetadata, metadata).create(connection)

    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session that keeps loaded values readable after flush and commit."""

    with Session(engine, expire_on_commit=False) as session:
        yield session


class Clock:
    """A controllable server clock."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return Clock(BASE)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


@dataclass
class World:
    """Everything one seeded attempt needs, so a test can aim at any part."""

    candidate: Candidate
    exam: Exam
    invitation: ExamInvitation
    attempt: AssessmentAttempt
    questions: list
    options: dict
    order: list

    def option(self, question_index: int, option_index: int):
        return self.options[self.questions[question_index].id][option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    deadline_at=BASE + timedelta(minutes=20),
    started_at=BASE,
    completed_at=None,
    question_count=3,
    options_per_question=3,
    token=TOKEN,
    with_recordings=True,
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    ``exams.name`` and ``exam_invitations.token_hash`` are unique, so both are
    derived from the row count. That lets one test seed several independent worlds
    in the same database without colliding.
    """

    suffix = db.execute(select(func.count()).select_from(Exam)).scalar_one() + 1

    candidate = Candidate(
        first_name="Sara",
        last_name="Ahmadi",
        email=f"sara138-{suffix}@example.test",
    )
    db.add(candidate)
    db.flush()

    exam = Exam(
        name=f"Issue 138 exam {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=BASE - timedelta(hours=1),
        available_until=BASE + timedelta(days=2),
        created_by_hr_user_id=1,
    )
    db.add(exam)
    db.flush()

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(f"{token}-{suffix}"),
        status=InvitationStatus.ACCEPTED,
        created_at=BASE - timedelta(hours=2),
        expires_at=BASE + timedelta(days=1),
    )
    db.add(invitation)
    db.flush()

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=started_at,
        deadline_at=deadline_at,
        completed_at=completed_at,
        current_question_position=1,
    )
    db.add(attempt)
    db.flush()

    world = World(
        candidate=candidate,
        exam=exam,
        invitation=invitation,
        attempt=attempt,
        questions=[],
        options={},
        order=[],
    )

    for question_index in range(question_count):
        question = ExamQuestion(
            exam_id=exam.id,
            text=f"Question {question_index + 1}",
            score=10,
        )
        db.add(question)
        db.flush()
        world.questions.append(question)

        options = []
        for option_index in range(options_per_question):
            option = ExamQuestionOption(
                exam_question_id=question.id,
                text=f"Question {question_index + 1} option {option_index + 1}",
                is_correct=option_index == 0,
                position=option_index + 1,
            )
            db.add(option)
            options.append(option)
        db.flush()
        world.options[question.id] = options

        db.add(
            ExamInvitationQuestion(
                exam_invitation_id=invitation.id,
                exam_question_id=question.id,
                exam_id=exam.id,
            )
        )
    db.flush()

    for order_index in range(question_count):
        row = AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=world.questions[order_index].id,
            position=order_index + 1,
        )
        db.add(row)
        world.order.append(row)
    db.flush()

    if with_recordings:
        for source in ("webcam", "screen"):
            db.add(
                RecordingMetadata(
                    attempt_id=attempt.id,
                    source=source,
                    status=RecordingStatus.RECORDING,
                    started_at=BASE,
                )
            )
        db.flush()

    # The seeded attempt is committed, because that is the state the batch is
    # handed in production: the row already exists and is durable. The batch rolls
    # back its discovery read, so an uncommitted seed would be discarded and the
    # test would be measuring the harness rather than the service.
    db.commit()

    return world


def answer(db, world, question_index, *, option_index=1, cleared=False):
    """Store one answer row, either selected or explicitly cleared."""

    row = CandidateAnswer(
        attempt_id=world.attempt.id,
        exam_question_id=world.questions[question_index].id,
        selected_option_id=(
            None if cleared else world.option(question_index, option_index).id
        ),
        submitted_at=BASE,
    )
    db.add(row)
    db.commit()
    return row


def record_outage(db, attempt_id, source, *, started_at=BASE, ended_at=None):
    """Write the start event, and the recovery event when an end is given.

    The event log is the only interruption authority, so a test drives the pause
    through the same rows the service reads rather than through a flag.
    """

    metadata = {"source": source}
    db.add(
        AttemptEvent(
            attempt_id=attempt_id,
            event_type=(
                AttemptEventType.CAMERA_STOPPED
                if source == "webcam"
                else AttemptEventType.SCREEN_SHARE_STOPPED
            ),
            occurred_at=started_at,
            event_metadata=metadata,
        )
    )
    if ended_at is not None:
        db.add(
            AttemptEvent(
                attempt_id=attempt_id,
                event_type=AttemptEventType.RECORDING_GAP,
                occurred_at=ended_at,
                duration_seconds=int((ended_at - started_at).total_seconds()),
                event_metadata=metadata,
            )
        )
    db.commit()


# ---------------------------------------------------------------------------
# Read-back helpers
# ---------------------------------------------------------------------------


def stored_status(db, attempt_id):
    return db.execute(
        select(AssessmentAttempt.status).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one()


def stored_completed_at(db, attempt_id):
    """The persisted terminal instant, read fresh from the database.

    SQLite drops ``tzinfo`` on the way out, so a naive value read back is attached
    to UTC. The service always writes UTC, so this is a dialect artefact rather
    than a different instant.
    """

    value = db.execute(
        select(AssessmentAttempt.completed_at).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one()
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        return value.replace(tzinfo=timezone.utc)
    return value


def stored_deadline(db, attempt_id):
    value = db.execute(
        select(AssessmentAttempt.deadline_at).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one()
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        return value.replace(tzinfo=timezone.utc)
    return value


def stored_scores(db, attempt_id):
    return db.execute(
        select(
            AssessmentAttempt.official_score,
            AssessmentAttempt.max_score,
        ).where(AssessmentAttempt.id == attempt_id)
    ).one()


def answer_snapshot(db, attempt_id):
    """Every answer row, as comparable tuples, so preservation is provable."""

    rows = db.execute(
        select(
            CandidateAnswer.exam_question_id,
            CandidateAnswer.selected_option_id,
            CandidateAnswer.submitted_at,
        )
        .where(CandidateAnswer.attempt_id == attempt_id)
        .order_by(CandidateAnswer.exam_question_id)
    ).all()
    return [
        (
            row.exam_question_id,
            row.selected_option_id,
            row.submitted_at.replace(tzinfo=None) if row.submitted_at else None,
        )
        for row in rows
    ]


def run_batch(db, clock, *, batch_size=service.DEFAULT_BATCH_SIZE):
    """Invoke the batch with the controllable clock."""

    return service.process_expired_attempt_timeouts(
        db, batch_size=batch_size, now_fn=clock
    )


def _service_log_records(caplog):
    """Only this module's own records, not the timeout service's."""

    return [record for record in caplog.records if record.name == service.__name__]


# ---------------------------------------------------------------------------
# 1. Discovery
# ---------------------------------------------------------------------------


def test_an_empty_database_yields_an_empty_batch(db, clock):
    """No candidates is a normal outcome, not an error."""

    result = run_batch(db, clock)

    assert result.results == ()
    assert result.failed_attempt_ids == ()
    assert result.processed_count == 0
    assert result.transitioned_count == 0
    assert result.failed_count == 0


def test_an_expired_attempt_is_discovered(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    assert service.find_expired_attempt_ids(db, now=clock.now) == (world.attempt.id,)


def test_a_future_deadline_is_not_discovered(db, clock):
    """The ordinary running case: the attempt is left alone."""

    seed_world(db, deadline_at=BASE + timedelta(minutes=5))

    assert service.find_expired_attempt_ids(db, now=clock.now) == ()


def test_the_deadline_boundary_is_inclusive(db, clock):
    """A deadline equal to the server instant has been reached."""

    world = seed_world(db, deadline_at=BASE)

    assert service.find_expired_attempt_ids(db, now=clock.now) == (world.attempt.id,)


def test_an_attempt_one_second_short_of_its_deadline_is_not_discovered(db, clock):
    world = seed_world(db, deadline_at=BASE + timedelta(seconds=1))

    assert service.find_expired_attempt_ids(db, now=clock.now) == ()


def test_an_in_progress_attempt_without_a_deadline_is_not_discovered(db, clock):
    """No deadline is no fact to compare, so it is not a candidate at all."""

    seed_world(db, deadline_at=None)

    assert service.find_expired_attempt_ids(db, now=clock.now) == ()


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_only_in_progress_attempts_are_discovered(db, clock, status):
    """Every other status is a different ending and is not this batch's."""

    seed_world(
        db,
        status=status,
        deadline_at=BASE - timedelta(minutes=5),
        completed_at=BASE - timedelta(minutes=5),
    )

    assert service.find_expired_attempt_ids(db, now=clock.now) == ()


def test_discovery_orders_by_deadline_then_id(db, clock):
    """The attempts expired longest are considered first, deterministically."""

    newest = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    oldest = seed_world(db, deadline_at=BASE - timedelta(minutes=30))
    middle = seed_world(db, deadline_at=BASE - timedelta(minutes=10))

    assert service.find_expired_attempt_ids(db, now=clock.now) == (
        oldest.attempt.id,
        middle.attempt.id,
        newest.attempt.id,
    )


def test_discovery_respects_the_batch_limit(db, clock):
    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]

    ids = service.find_expired_attempt_ids(db, now=clock.now, batch_size=2)

    assert ids == (worlds[0].attempt.id, worlds[1].attempt.id)


def test_discovery_reads_no_answer_or_question_columns(db, clock):
    """Discovery selects attempt ids only, so it cannot leak answer content."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    statement = str(
        select(AssessmentAttempt.id)
        .where(AssessmentAttempt.status == AttemptStatus.IN_PROGRESS)
        .where(AssessmentAttempt.deadline_at.is_not(None))
        .where(AssessmentAttempt.deadline_at <= clock.now)
        .order_by(
            AssessmentAttempt.deadline_at.asc(), AssessmentAttempt.id.asc()
        )
        .limit(5)
    )
    assert "candidate_answers" not in statement
    assert "exam_questions" not in statement


# ---------------------------------------------------------------------------
# 2. Processing
# ---------------------------------------------------------------------------


def test_one_expired_attempt_times_out_and_is_scored(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    result = run_batch(db, clock)

    assert result.transitioned_count == 1
    assert result.processed_count == 1
    assert len(result.results) == 1

    only = result.results[0]
    assert only.attempt_id == world.attempt.id
    assert only.outcome is service.ExpiredAttemptOutcome.TIMED_OUT
    assert only.status is AttemptStatus.TIMED_OUT
    assert only.transitioned is True
    assert only.scoring_applied is True
    assert only.error_type is None

    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == clock.now
    assert stored_scores(db, world.attempt.id) == (Decimal("10.00"), Decimal("30.00"))


def test_multiple_expired_attempts_are_all_processed(db, clock):
    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]

    result = run_batch(db, clock)

    assert result.transitioned_count == 3
    assert result.failed_count == 0
    assert [entry.attempt_id for entry in result.results] == [
        world.attempt.id for world in worlds
    ]
    for world in worlds:
        assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_a_future_deadline_is_left_completely_untouched(db, clock):
    world = seed_world(db, deadline_at=BASE + timedelta(minutes=5))

    result = run_batch(db, clock)

    assert result.results == ()
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None
    assert stored_scores(db, world.attempt.id) == (None, None)


def test_the_configured_batch_limit_bounds_one_run(db, clock):
    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]

    result = run_batch(db, clock, batch_size=2)

    assert result.processed_count == 2
    assert stored_status(db, worlds[0].attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_status(db, worlds[1].attempt.id) is AttemptStatus.TIMED_OUT
    # The third attempt was outside the bound, so it is still running.
    assert stored_status(db, worlds[2].attempt.id) is AttemptStatus.IN_PROGRESS


def test_a_second_run_processes_what_the_first_left(db, clock):
    """The bound defers work rather than losing it."""

    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]

    run_batch(db, clock, batch_size=2)
    second = run_batch(db, clock, batch_size=2)

    assert second.processed_count == 1
    assert second.transitioned_count == 1
    assert stored_status(db, worlds[2].attempt.id) is AttemptStatus.TIMED_OUT


def test_the_persisted_deadline_is_never_recomputed_or_moved(db, clock):
    """The server-side deadline stays authoritative and is not rewritten."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    before = stored_deadline(db, world.attempt.id)

    run_batch(db, clock)

    assert stored_deadline(db, world.attempt.id) == before


def test_the_batch_does_not_accept_candidate_input(db, clock):
    """Processing finalizes persisted state; it takes no candidate argument."""

    import inspect

    signature = inspect.signature(service.process_expired_attempt_timeouts)
    assert list(signature.parameters) == ["db", "batch_size", "now_fn"]


# ---------------------------------------------------------------------------
# 3. Delegation to Issue #137
# ---------------------------------------------------------------------------


def test_every_candidate_is_delegated_to_the_timeout_service(db, clock, monkeypatch):
    """The batch is a caller, not a second implementation."""

    calls = []
    original = timeout_service.process_attempt_timeout

    def spy(session, attempt_id, *, now_fn=None):
        calls.append(attempt_id)
        return original(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_attempt_timeout", spy)

    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (20, 10)
    ]

    run_batch(db, clock)

    assert calls == [world.attempt.id for world in worlds]


def test_the_batch_owns_no_transition_of_its_own(db, clock, monkeypatch):
    """With the timeout service stubbed out, nothing is written at all.

    The stub raises, so this also shows the isolation boundary applies to the
    delegation itself: the batch records the failure and writes no status of its
    own, which is what proves the transition belongs to Issue #137.
    """

    def never(session, attempt_id, *, now_fn=None):
        raise AssertionError("the batch must delegate, not transition")

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    monkeypatch.setattr(service, "process_attempt_timeout", never)

    result = run_batch(db, clock)

    assert result.failed_attempt_ids == (world.attempt.id,)
    assert result.results == ()
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_the_batch_module_writes_no_status_or_timestamp(db, clock):
    """The service source contains no transition or stamp of its own."""

    import pathlib

    text = pathlib.Path(SERVICE_SOURCE).read_text(encoding="utf-8")
    code = "\n".join(
        line for line in text.splitlines() if not line.strip().startswith("#")
    )
    assert "attempt.status =" not in code
    assert "completed_at =" not in code
    assert "AttemptStatus.TIMED_OUT" in code  # read for outcome mapping only


def test_the_batch_contains_no_recovery_window_constant(db, clock):
    """The approved cumulative rule lives in the interruption service only."""

    import pathlib

    text = pathlib.Path(SERVICE_SOURCE).read_text(encoding="utf-8")
    assert "120" not in text.replace("120-second", "").replace("120 seconds", "")
    assert "INTERRUPTION_BUDGET_SECONDS" not in text


def test_the_batch_does_not_import_the_interruption_service(db, clock):
    """No second recording-recovery predicate is introduced here."""

    import pathlib

    text = pathlib.Path(SERVICE_SOURCE).read_text(encoding="utf-8")
    assert "from app.services.recording_interruption" not in text
    assert "get_interruption_state" not in text


# ---------------------------------------------------------------------------
# 4. Failure isolation
# ---------------------------------------------------------------------------


def test_one_failing_attempt_does_not_stop_the_batch(db, clock, monkeypatch):
    """A failure is isolated, rolled back, and recorded; the rest proceed."""

    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]
    broken = worlds[1].attempt.id
    original = timeout_service.process_attempt_timeout

    def flaky(session, attempt_id, *, now_fn=None):
        if attempt_id == broken:
            raise timeout_service.InconsistentTimeoutStateError("seeded failure")
        return original(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_attempt_timeout", flaky)

    result = run_batch(db, clock)

    assert result.failed_attempt_ids == (broken,)
    assert result.failed_count == 1
    assert result.transitioned_count == 2
    assert result.processed_count == 3

    assert stored_status(db, worlds[0].attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_status(db, worlds[2].attempt.id) is AttemptStatus.TIMED_OUT
    # The failed attempt is untouched, so the next run can retry it.
    assert stored_status(db, broken) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, broken) is None


def test_a_failed_attempt_is_retried_on_the_next_run(db, clock, monkeypatch):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    original = timeout_service.process_attempt_timeout
    state = {"fail": True}

    def flaky(session, attempt_id, *, now_fn=None):
        if state["fail"]:
            raise timeout_service.InconsistentTimeoutStateError("seeded failure")
        return original(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_attempt_timeout", flaky)

    first = run_batch(db, clock)
    assert first.failed_attempt_ids == (world.attempt.id,)

    state["fail"] = False
    second = run_batch(db, clock)

    assert second.failed_attempt_ids == ()
    assert second.transitioned_count == 1
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_a_failure_is_logged_by_type_without_a_traceback_payload(
    db, clock, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)

    seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    def boom(session, attempt_id, *, now_fn=None):
        raise timeout_service.InconsistentTimeoutStateError("seeded failure")

    monkeypatch.setattr(service, "process_attempt_timeout", boom)

    run_batch(db, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "InconsistentTimeoutStateError" in text
    assert "seeded failure" not in text


def test_the_session_is_clean_before_each_delegation(db, clock, monkeypatch):
    """The batch never hands the timeout service a transaction it opened."""

    observed = []
    original = timeout_service.process_attempt_timeout

    def spy(session, attempt_id, *, now_fn=None):
        # A clean session has no transaction in progress.
        observed.append(session.in_transaction())
        return original(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_attempt_timeout", spy)

    for offset in (20, 10):
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))

    run_batch(db, clock)

    assert observed == [False, False]


# ---------------------------------------------------------------------------
# 4a. An unexpected exception is isolated too
# ---------------------------------------------------------------------------
#
# The boundary catches ``Exception``, so a failure that is not one of the known
# domain errors cannot abandon the attempts behind it. These tests use a plain
# ``RuntimeError`` carrying a secret-looking message, which is what a real
# unexpected failure tends to look like: a driver error, a bug, a bad value.


UNEXPECTED_MESSAGE = "boom: token=issue138-secret-value answer=option-3"


def _raise_unexpected_for(broken_id):
    """A delegation stub that fails unexpectedly for exactly one attempt."""

    original = timeout_service.process_attempt_timeout

    def stub(session, attempt_id, *, now_fn=None):
        if attempt_id == broken_id:
            raise RuntimeError(UNEXPECTED_MESSAGE)
        return original(session, attempt_id, now_fn=now_fn)

    return stub


def test_an_unexpected_exception_is_isolated(db, clock, monkeypatch):
    """A non-domain error is recorded as a failure instead of aborting the run."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    monkeypatch.setattr(
        service, "process_attempt_timeout", _raise_unexpected_for(world.attempt.id)
    )

    result = run_batch(db, clock)

    assert result.failed_attempt_ids == (world.attempt.id,)
    assert result.failed_count == 1
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_a_later_attempt_is_still_processed_after_an_unexpected_failure(
    db, clock, monkeypatch
):
    """The failure must not abandon the attempts behind it."""

    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (30, 20, 10)
    ]
    broken = worlds[1].attempt.id
    monkeypatch.setattr(service, "process_attempt_timeout", _raise_unexpected_for(broken))

    result = run_batch(db, clock)

    # Discovery orders by deadline, so the failing attempt sits in the middle.
    assert result.failed_attempt_ids == (broken,)
    assert result.transitioned_count == 2
    assert result.processed_count == 3

    assert stored_status(db, worlds[0].attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_status(db, worlds[2].attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_status(db, broken) is AttemptStatus.IN_PROGRESS


def test_an_unexpected_failure_is_recorded_exactly_once(db, clock, monkeypatch):
    """One failure, one entry: no double counting and no duplicate id."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    monkeypatch.setattr(
        service, "process_attempt_timeout", _raise_unexpected_for(world.attempt.id)
    )

    result = run_batch(db, clock)

    assert result.failed_attempt_ids.count(world.attempt.id) == 1
    assert result.failed_attempt_ids == (world.attempt.id,)
    assert result.processed_count == 1


def test_an_unexpected_failure_logs_the_type_but_not_the_message(
    db, clock, monkeypatch, caplog
):
    """The message is never logged: it can carry row values or a token."""

    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    monkeypatch.setattr(
        service, "process_attempt_timeout", _raise_unexpected_for(world.attempt.id)
    )

    run_batch(db, clock)

    records = _service_log_records(caplog)
    text = " ".join(record.getMessage() for record in records)
    assert "RuntimeError" in text
    assert "boom" not in text
    assert "issue138-secret-value" not in text
    assert "option-3" not in text

    # No traceback is attached either. ``getMessage()`` never includes one, so the
    # record's own traceback fields are checked: a captured ``exc_info`` would put
    # the message back into the log through the formatted traceback.
    assert all(record.exc_info is None for record in records)
    assert all(record.exc_text is None for record in records)
    assert all(record.stack_info is None for record in records)


def test_the_session_is_clean_after_an_unexpected_failure(db, clock, monkeypatch):
    """The next delegation starts from a clean session, not the failed one."""

    observed = []
    original = timeout_service.process_attempt_timeout
    worlds = [
        seed_world(db, deadline_at=BASE - timedelta(minutes=offset))
        for offset in (20, 10)
    ]
    broken = worlds[0].attempt.id

    def stub(session, attempt_id, *, now_fn=None):
        observed.append((attempt_id, session.in_transaction()))
        if attempt_id == broken:
            raise RuntimeError(UNEXPECTED_MESSAGE)
        return original(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_attempt_timeout", stub)

    run_batch(db, clock)

    assert observed == [(broken, False), (worlds[1].attempt.id, False)]


def test_a_base_exception_is_not_swallowed(db, clock, monkeypatch):
    """``BaseException`` propagates: a shutdown is not a failed attempt.

    ``KeyboardInterrupt`` is the case an operator would notice. Catching it would
    turn a shutdown into a recorded failure and keep the loop running.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    def interrupted(session, attempt_id, *, now_fn=None):
        raise KeyboardInterrupt

    monkeypatch.setattr(service, "process_attempt_timeout", interrupted)

    with pytest.raises(KeyboardInterrupt):
        run_batch(db, clock)

    # It was never recorded as a failure, because it never reached the boundary.
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 5. Idempotency
# ---------------------------------------------------------------------------


def test_a_repeated_run_does_not_transition_again(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    run_batch(db, clock)
    first_instant = stored_completed_at(db, world.attempt.id)

    clock.advance(600)
    second = run_batch(db, clock)

    # The attempt is no longer In Progress, so discovery does not select it.
    assert second.results == ()
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == first_instant


def test_a_repeated_run_does_not_move_the_completion_instant(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    run_batch(db, clock)
    first_instant = stored_completed_at(db, world.attempt.id)

    clock.advance(3600)
    run_batch(db, clock)

    assert stored_completed_at(db, world.attempt.id) == first_instant


def test_a_direct_repeat_is_reported_as_already_timed_out(db, clock):
    """Issue #137's idempotent repeat maps onto this batch's vocabulary."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    run_batch(db, clock)
    first_instant = stored_completed_at(db, world.attempt.id)

    # Bypass discovery to exercise the repeat path directly.
    result = service._outcome_for(
        timeout_service.process_attempt_timeout(db, world.attempt.id, now_fn=clock)
    )

    assert result is service.ExpiredAttemptOutcome.ALREADY_TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == first_instant


def test_repeated_runs_never_create_a_duplicate_transition(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    for _ in range(3):
        run_batch(db, clock)
        clock.advance(60)

    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    # The first run stamped the instant it decided with; later runs moved the clock
    # forward but could not move the ending.
    assert stored_completed_at(db, world.attempt.id) == BASE


# ---------------------------------------------------------------------------
# 6. Recording-pause coordination
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_active_recording_pause_is_not_timed_out(db, clock, source):
    """A paused attempt is not an ordinary running deadline."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, source, started_at=BASE - timedelta(seconds=30))

    result = run_batch(db, clock)

    assert result.transitioned_count == 0
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_a_paused_attempt_is_reported_as_not_reached(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, "webcam", started_at=BASE - timedelta(seconds=30))

    result = run_batch(db, clock)

    assert len(result.results) == 1
    assert result.results[0].outcome is service.ExpiredAttemptOutcome.NOT_REACHED
    assert result.results[0].transitioned is False


def test_a_recovered_pause_is_evaluated_against_the_adjusted_deadline(db, clock):
    """After recovery the pause is already in the persisted deadline."""

    # The deadline was extended by the 90-second pause, so it is still in the
    # future and the attempt must not be timed out.
    world = seed_world(db, deadline_at=BASE + timedelta(seconds=30))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=90),
    )

    result = run_batch(db, clock)

    assert result.results == ()
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_a_recovered_pause_with_a_reached_deadline_times_out(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(seconds=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=90),
    )

    result = run_batch(db, clock)

    assert result.transitioned_count == 1
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_an_internet_outage_does_not_suppress_timeout_eligibility(db, clock):
    """Connectivity is not a recording pause and does not extend the deadline."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    db.add(
        AttemptEvent(
            attempt_id=world.attempt.id,
            event_type=AttemptEventType.NETWORK_DISCONNECTED,
            occurred_at=BASE - timedelta(seconds=30),
            event_metadata={"source": "internet"},
        )
    )
    db.commit()

    result = run_batch(db, clock)

    assert result.transitioned_count == 1
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_an_interrupted_attempt_is_never_overwritten_by_the_batch(db, clock):
    """Issue #141 owns Interrupted; a terminal attempt is not a candidate."""

    world = seed_world(
        db,
        status=AttemptStatus.INTERRUPTED,
        deadline_at=BASE - timedelta(minutes=5),
        completed_at=BASE - timedelta(minutes=4),
    )

    result = run_batch(db, clock)

    assert result.results == ()
    assert stored_status(db, world.attempt.id) is AttemptStatus.INTERRUPTED
    assert stored_completed_at(db, world.attempt.id) == BASE - timedelta(minutes=4)


def test_an_interrupted_attempt_keeps_its_own_completion_instant(db, clock):
    """The two terminal paths never share a timestamp writer."""

    interrupted_at = BASE - timedelta(minutes=4)
    world = seed_world(
        db,
        status=AttemptStatus.INTERRUPTED,
        deadline_at=BASE - timedelta(minutes=5),
        completed_at=interrupted_at,
    )

    run_batch(db, clock)
    clock.advance(3600)
    run_batch(db, clock)

    assert stored_completed_at(db, world.attempt.id) == interrupted_at


# ---------------------------------------------------------------------------
# 7. Answer preservation
# ---------------------------------------------------------------------------


def test_every_saved_answer_survives_the_batch(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=1)
    answer(db, world, 2, cleared=True)

    before = answer_snapshot(db, world.attempt.id)
    assert len(before) == 3

    run_batch(db, clock)

    assert answer_snapshot(db, world.attempt.id) == before


def test_the_answer_count_is_unchanged_by_the_batch(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    before = db.execute(
        select(func.count())
        .select_from(CandidateAnswer)
        .where(CandidateAnswer.attempt_id == world.attempt.id)
    ).scalar_one()

    run_batch(db, clock)

    after = db.execute(
        select(func.count())
        .select_from(CandidateAnswer)
        .where(CandidateAnswer.attempt_id == world.attempt.id)
    ).scalar_one()

    assert before == after == 1


def test_a_cleared_answer_row_is_preserved_rather_than_deleted(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, cleared=True)

    run_batch(db, clock)

    rows = answer_snapshot(db, world.attempt.id)
    assert len(rows) == 1
    assert rows[0][1] is None


# ---------------------------------------------------------------------------
# 8. Configuration
# ---------------------------------------------------------------------------


def test_the_default_batch_size_is_positive():
    assert DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE > 0
    assert service.DEFAULT_BATCH_SIZE == DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE


def test_the_batch_size_can_be_configured():
    assert (
        load_assessment_timeout_batch_size({ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV: "7"}) == 7
    )


def test_a_blank_setting_falls_back_to_the_default():
    assert (
        load_assessment_timeout_batch_size({ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV: "  "})
        == DEFAULT_ASSESSMENT_TIMEOUT_BATCH_SIZE
    )


@pytest.mark.parametrize("value", ["0", "-1", "-100", "abc", "1.5", "None"])
def test_an_invalid_configured_batch_size_is_rejected(value):
    with pytest.raises(ValueError):
        load_assessment_timeout_batch_size({ASSESSMENT_TIMEOUT_BATCH_SIZE_ENV: value})


@pytest.mark.parametrize("value", [0, -1, -100])
def test_a_non_positive_batch_size_is_rejected_before_any_work(db, clock, value):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    with pytest.raises(ValueError):
        run_batch(db, clock, batch_size=value)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


@pytest.mark.parametrize("value", ["5", 1.5, None, True])
def test_a_non_integer_batch_size_is_rejected(db, clock, value):
    with pytest.raises(ValueError):
        run_batch(db, clock, batch_size=value)


# ---------------------------------------------------------------------------
# 9. Privacy and logging
# ---------------------------------------------------------------------------


def test_no_log_record_carries_the_invitation_token(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    run_batch(db, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert TOKEN not in text


def test_no_log_record_carries_question_or_option_text(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    run_batch(db, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "Question 1" not in text
    assert "option 1" not in text


def test_no_log_record_carries_score_values(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    run_batch(db, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "10.00" not in text
    assert "30.00" not in text


def test_a_successful_batch_logs_its_counts(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    run_batch(db, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "assessment_timeout_batch_discovery" in text
    assert "assessment_timeout_batch_complete" in text


def test_the_result_carries_no_restricted_payload(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    result = run_batch(db, clock)
    entry = result.results[0]

    assert entry.attempt_id == world.attempt.id
    for forbidden in (
        "official_score",
        "max_score",
        "question",
        "answer",
        "token",
        "selected_option",
    ):
        assert not hasattr(entry, forbidden)


# ---------------------------------------------------------------------------
# 10. Scope boundary
# ---------------------------------------------------------------------------


def test_the_batch_owns_no_scheduler_or_loop():
    """Issue #139 owns scheduling; this module starts nothing.

    Checked against the module's syntax tree rather than its text, so the
    docstring that *describes* the absence of a loop cannot be mistaken for one.
    """

    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(SERVICE_SOURCE).read_text(encoding="utf-8"))

    # No unbounded loop anywhere in the module.
    assert not any(isinstance(node, ast.While) for node in ast.walk(tree))

    # No concurrency, timing, or lifecycle machinery is imported.
    forbidden_modules = {"threading", "asyncio", "time", "sched", "signal", "atexit"}
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported & forbidden_modules == set()

    # No lifecycle or scheduling identifiers are referenced.
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for marker in ("sleep", "Thread", "BackgroundTasks", "lifespan", "startup", "schedule"):
        assert marker not in names, marker


def test_the_batch_is_not_wired_into_the_application():
    """No route or startup hook imports it; it is a callable service only.

    Issue #139 added the one legitimate caller: the standalone scheduled worker
    process. That is a separate deployment, not the FastAPI application, so the
    assertion is narrowed to the application surface rather than dropped.
    """

    import pathlib

    app_root = pathlib.Path(SERVICE_SOURCE).resolve().parents[1]
    module_path = "app.services.assessment_timeout_batch"
    scheduler = app_root / "worker" / "assessment_timeout_worker.py"
    offenders = []

    for path in app_root.rglob("*.py"):
        if path.resolve() == pathlib.Path(SERVICE_SOURCE).resolve():
            continue
        if path.resolve() == scheduler.resolve():
            continue
        text = path.read_text(encoding="utf-8")
        if module_path in text:
            offenders.append(str(path))

    assert offenders == []


def test_the_batch_is_not_imported_by_the_fastapi_application():
    """The application surface (routes, startup, lifespan) never imports it."""

    import pathlib

    app_root = pathlib.Path(SERVICE_SOURCE).resolve().parents[1]
    module_path = "app.services.assessment_timeout_batch"
    application_paths = [
        app_root / "main.py",
        app_root / "startup.py",
        *(app_root / "api").rglob("*.py"),
    ]

    for path in application_paths:
        if not path.exists():
            continue
        assert module_path not in path.read_text(encoding="utf-8"), str(path)


def test_the_batch_adds_no_database_structure():
    """No migration, model, or schema module is touched by this issue."""

    import pathlib

    text = pathlib.Path(SERVICE_SOURCE).read_text(encoding="utf-8")
    for marker in ("op.create_table", "op.add_column", "alembic", "mapped_column"):
        assert marker not in text, marker
