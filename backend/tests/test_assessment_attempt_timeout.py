"""Issue #137 tests: the assessment attempt timeout service.

Isolation
---------
``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it, and no PostgreSQL server is contacted.

The suite runs on in-memory SQLite created from the real ORM metadata. That proves
the expiration rule including its boundary, the lifecycle refusals, the
preservation of saved answers, the rejection of answer changes after the timeout,
the idempotent repeat, the two transaction boundaries, and the privacy of what is
logged. It does **not** prove PostgreSQL row locking or real concurrent
serialization: ``FOR UPDATE`` is a no-op on SQLite, and a test that claimed
otherwise would be claiming something the dialect cannot support. Concurrency is
therefore exercised as repeated sequential execution, which is what the dialect can
actually demonstrate.
"""

import copy
from io import BytesIO
import logging
import os
from pathlib import Path
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal

os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue137:issue137@127.0.0.1:1/issue137_test_unused"
)

import pytest  # noqa: E402
from sqlalchemy import (  # noqa: E402
    Column,
    ForeignKeyConstraint,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.candidate import Candidate  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.recording_metadata import (  # noqa: E402
    RecordingMetadata,
    RecordingStatus,
)
from app.services import assessment_attempt_timeout as service  # noqa: E402
from app.services import candidate_answer_auto_save as auto_save  # noqa: E402
from app.services.assessment_attempt_timeout import (  # noqa: E402
    AttemptNotFoundError,
    AttemptNotExpirableError,
    InconsistentTimeoutStateError,
    process_attempt_timeout,
)
from app.services.candidate_answer_auto_save import (  # noqa: E402
    AnswerNotWritableError,
    save_candidate_answer,
)
from app.services.invitation_token import hash_invitation_token  # noqa: E402
from app.services.recording_interruption import (  # noqa: E402
    InterruptionSource,
    report_source_recovered,
)
from app.services.candidate_recording_media import (  # noqa: E402
    persist_chunk,
    recording_root,
)
from app.services.recording_finalization import (  # noqa: E402
    InconsistentRecordingFinalizationStateError,
)

BASE = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
TOKEN = "issue137-timeout-token-value"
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
    ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    without a generated value on this dialect.

    Every constraint except the foreign keys is carried over as an independent
    copy. The copies matter: handing a production ``Constraint`` object to a new
    ``Table`` makes SQLAlchemy re-parent it, rebinding ``constraint.table`` to
    the throwaway table while the object stays in the production table's
    constraint set. Anything that later reaches a constraint through
    ``constraint.table`` -- as ``test_exam_publication`` does when it relaxes a
    CHECK -- then edits the wrong table and the production constraint survives.
    ``copy.copy`` gives each temporary table its own constraint objects, so the
    production metadata is never touched. ``Constraint.copy()`` would do the
    same but is deprecated since 1.4.

    The foreign keys cannot be carried over: a ``ForeignKeyConstraint`` object
    is already bound to the original table's columns, and re-parenting it into a
    new ``Table`` is refused. The composite keys this suite depends on are
    therefore declared explicitly in the fixture, with string targets resolved
    against the shared metadata, so the database-level guarantees being tested
    are genuinely enforced rather than assumed.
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
        copy.copy(constraint)
        for constraint in list(model.__table__.constraints)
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

    # ``candidate_answers`` keeps the two composite foreign keys the answer
    # preservation and post-timeout rejection tests depend on: (attempt_id,
    # exam_question_id) must exist in the attempt's own order, and
    # (selected_option_id, exam_question_id) must exist in the option table.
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
        _table_from(AttemptQuestionOrder, metadata).create(connection)
        _table_from(
            CandidateAnswer, metadata, extra_constraints=answer_constraints
        ).create(connection)
        # ``AssessmentAttempt`` declares ``events`` and ``recordings``
        # relationships, so deleting an attempt loads both collections. They are
        # created empty so that delete path works; nothing in this suite writes to
        # them.
        #
        # ``attempt_events.event_metadata`` declares a PostgreSQL server default of
        # ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
        # duration of the create and restored in ``finally``, leaving the model
        # metadata exactly as declared.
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
    questions: list = field(default_factory=list)
    options: dict = field(default_factory=dict)
    order: list = field(default_factory=list)

    def options_of(self, index: int) -> list:
        return self.options[self.questions[index].id]

    def option(self, question_index: int, option_index: int) -> ExamQuestionOption:
        return self.options_of(question_index)[option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    question_count=3,
    options_per_question=3,
    token=TOKEN,
    started_at=BASE,
    deadline_at=BASE + timedelta(minutes=20),
    expires_at=BASE + timedelta(days=1),
    completed_at=None,
    exam_name=None,
    candidate_email=None,
    create_attempt=True,
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    ``exams.name`` is unique, so the name is derived from the attempt count when
    the caller does not name one. That lets a single test seed two independent
    worlds without colliding.
    """

    suffix = db.execute(select(func.count()).select_from(Exam)).scalar_one() + 1
    if exam_name is None:
        exam_name = f"Issue 137 exam {suffix}"
    if candidate_email is None:
        candidate_email = f"sara137-{suffix}@example.test"

    candidate = Candidate(
        first_name="Sara", last_name="Ahmadi", email=candidate_email
    )
    db.add(candidate)
    db.flush()

    exam = Exam(
        name=exam_name,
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
        token_hash=hash_invitation_token(token),
        status=InvitationStatus.ACCEPTED,
        created_at=BASE - timedelta(hours=2),
        expires_at=expires_at,
    )
    db.add(invitation)
    db.flush()

    attempt = None
    if create_attempt:
        attempt = AssessmentAttempt(
            exam_id=exam.id,
            candidate_id=candidate.id,
            exam_invitation_id=invitation.id,
            status=status,
            started_at=started_at,
            deadline_at=deadline_at,
            completed_at=completed_at,
            current_question_position=position,
        )
        db.add(attempt)
        db.flush()

    world = World(
        candidate=candidate,
        exam=exam,
        invitation=invitation,
        attempt=attempt,
    )

    for question_index in range(question_count):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Question {question_index + 1}",
            score=10,
        )
        db.add(question)
        db.flush()
        world.questions.append(question)

        options = []
        for option_index in range(options_per_question):
            option = ExamQuestionOption(
                exam_invitation_id=invitation.id,
                exam_question_id=question.id,
                text=f"Question {question_index + 1} option {option_index + 1}",
                is_correct=option_index == 0,
                position=option_index + 1,
            )
            db.add(option)
            options.append(option)
        db.flush()
        world.options[question.id] = options
    db.flush()

    for order_index in range(question_count if attempt is not None else 0):
        row = AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=world.questions[order_index].id,
            position=order_index + 1,
        )
        db.add(row)
        world.order.append(row)
    db.flush()

    # The seeded attempt is committed, because that is the state the service is
    # handed in production: the row already exists and is durable, written by an
    # earlier request. The service rolls back the transaction it opens on its
    # no-op paths, so an uncommitted seed would be discarded by that rollback and
    # the test would be measuring the harness rather than the service.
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


def _failing_scoring(db_, attempt_id):
    """A scoring failure the service is designed to contain.

    The service contains the two failure families that mean "scoring could not be
    applied": Issue #135's own domain refusals and a persistence failure. It
    deliberately does not swallow anything else, so an unexpected programming
    error still surfaces. This raises a real ``SQLAlchemyError``, which is the
    persistence family and therefore the one a contained failure must be.
    """

    from sqlalchemy.exc import OperationalError

    raise OperationalError(
        "SELECT 1", {}, Exception("the score could not be persisted")
    )


def timeout(db, world, clock, *, attempt_id=None):
    return process_attempt_timeout(
        db,
        world.attempt.id if attempt_id is None else attempt_id,
        now_fn=clock,
    )


def stored_status(db, attempt_id):
    return db.execute(
        select(AssessmentAttempt.status).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one()


def stored_completed_at(db, attempt_id):
    """The stored completion instant, normalized to aware UTC.

    SQLite drops ``tzinfo`` on the way out, so a naive value read back here is
    attached to UTC. The service always writes UTC, so this normalizes rather than
    guesses, and comparisons stay meaningful on both dialects.
    """

    value = db.execute(
        select(AssessmentAttempt.completed_at).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one()
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stored_deadline(db, attempt_id):
    value = db.execute(
        select(AssessmentAttempt.deadline_at).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one()
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stored_scores(db, attempt_id):
    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == attempt_id
        )
    ).one()
    return row


def stored_answers(db, attempt_id):
    return (
        db.execute(
            select(CandidateAnswer)
            .where(CandidateAnswer.attempt_id == attempt_id)
            .order_by(CandidateAnswer.exam_question_id)
        )
        .scalars()
        .all()
    )


def answer_snapshot(db, attempt_id):
    """Every answer row as plain values, for before/after comparison."""

    return [
        (
            row.id,
            row.exam_question_id,
            row.selected_option_id,
            row.submitted_at,
        )
        for row in stored_answers(db, attempt_id)
    ]


# ---------------------------------------------------------------------------
# 1. Expiration rule, including the exact boundary
# ---------------------------------------------------------------------------


def test_an_expired_attempt_times_out_and_is_scored(db, clock):
    """The ordinary case: the deadline has passed, so the attempt ends."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    result = timeout(db, world, clock)

    assert result.status is AttemptStatus.TIMED_OUT
    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_the_timeout_stamps_the_server_instant_on_completed_at(db, clock):
    """``completed_at`` carries the server instant, not the deadline."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=5))

    result = timeout(db, world, clock)

    assert result.timed_out_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_the_boundary_is_inclusive(db, clock):
    """``deadline_at == server_now`` has been reached, so it expires.

    This is the exact condition ``deadline_at <= server_now``. A strict ``<``
    would leave an attempt running at the one instant its time is up.
    """

    world = seed_world(db, deadline_at=BASE)

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_one_second_before_the_deadline_does_not_expire(db, clock):
    """The boundary is inclusive on the deadline side only."""

    world = seed_world(db, deadline_at=BASE + timedelta(seconds=1))

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_the_deadline_is_read_from_the_row_not_recomputed(db, clock):
    """A persisted deadline is the authority, whatever the exam duration says.

    The seeded exam lasts 25 minutes, but the attempt's deadline is set to a
    different instant on purpose. If the service recomputed the deadline from
    ``started_at`` and the exam, this attempt would not expire.
    """

    world = seed_world(
        db,
        started_at=BASE - timedelta(minutes=2),
        deadline_at=BASE - timedelta(minutes=1),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_deadline(db, world.attempt.id) == BASE - timedelta(minutes=1)


def test_the_deadline_is_not_moved_by_the_timeout(db, clock):
    """The timeout records the ending; it does not rewrite the deadline."""

    deadline = BASE - timedelta(minutes=3)
    world = seed_world(db, deadline_at=deadline)

    timeout(db, world, clock)

    assert stored_deadline(db, world.attempt.id) == deadline


# ---------------------------------------------------------------------------
# 1b. Clock ordering: the server clock is read only after the row lock
# ---------------------------------------------------------------------------


def _is_attempt_lock_read(statement: str) -> bool:
    """Whether a statement is the locked read of the attempt row.

    The service locks the attempt with ``SELECT ... FROM assessment_attempts ...
    FOR UPDATE``. On SQLite ``FOR UPDATE`` is dropped from the emitted SQL, so the
    statement is identified by its table and its single-row ``id`` predicate
    instead of by the lock clause. That predicate is what ``_lock_attempt`` emits,
    and no other statement in a timeout run reads ``assessment_attempts`` by id
    before the decision, so the identification is unambiguous on both dialects.
    """

    normalized = " ".join(statement.split()).lower()
    return (
        "from assessment_attempts" in normalized
        and "assessment_attempts.id =" in normalized
    )


@contextmanager
def _trace_ordering(engine):
    """Trace statement execution and clock reads into one shared list.

    ``before_cursor_execute`` fires when a statement reaches the driver, so an
    entry here is proof the lock query was actually executed rather than merely
    constructed. The clock appends to the same list, so the two are ordered
    against each other in a single sequence.
    """

    order: list[str] = []

    def _before_cursor_execute(
        conn, cursor, statement, parameters, context, executemany
    ):
        if _is_attempt_lock_read(statement):
            order.append("lock")

    event.listen(engine, "before_cursor_execute", _before_cursor_execute)
    try:
        yield order
    finally:
        event.remove(engine, "before_cursor_execute", _before_cursor_execute)


def _recording_clock(order, instant):
    """A clock that records each read, so the read is ordered against the SQL."""

    def _clock():
        order.append("clock")
        return instant

    return _clock


def test_the_clock_is_read_only_after_the_row_lock_is_acquired(db, engine):
    """The ordering this service depends on, asserted on one timeline.

    The clock must not be read before the locked attempt row has been fetched.
    Reading it first would capture the instant while this run was still waiting
    for a row another run held, so the expiration decision and the ``completed_at``
    stamp could be older than the state they were compared against.

    The assertion is on the sequence, not on the presence of both events: every
    entry before the clock must be a lock read, so the test fails if the clock is
    read first, and also fails if the lock read never reached the driver. Issue
    #313's recording-pause coordination adds a second locked read of the attempt
    row (the read-only interruption state), which is why the prefix is asserted
    rather than an exact two-element list. A later ``lock`` entry is the scoring
    unit's own locked read, which happens after the transition is durable and is
    therefore not part of this ordering.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE))

    assert "clock" in order
    first_clock = order.index("clock")
    assert first_clock >= 1
    assert set(order[:first_clock]) == {"lock"}
    assert order.count("clock") == 1
    assert result.transitioned is True
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_a_future_deadline_also_reads_the_clock_after_the_lock(db, engine):
    """The ordering holds on the no-op path too, not only on the write path."""

    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE))

    assert "clock" in order
    first_clock = order.index("clock")
    assert first_clock >= 1
    assert set(order[:first_clock]) == {"lock"}
    assert order.count("clock") == 1
    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_the_clock_is_read_once_and_decides_both_the_comparison_and_the_stamp(
    db, engine
):
    """One reading, two uses: the boundary and ``completed_at`` cannot disagree.

    The deadline is exactly the instant the clock reports. If the comparison and
    the stamp were fed by two separate readings, a clock that advanced between them
    would either expire an attempt a moment early or stamp an instant it did not
    decide with.
    """

    world = seed_world(db, deadline_at=BASE)

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE))

    assert order.count("clock") == 1
    assert result.timed_out_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_a_repeated_run_reads_no_clock_at_all(db, engine):
    """The idempotent repeat reports the recorded ending; it measures nothing.

    A clock read on this path could only be used to overwrite an instant that is
    already recorded, so the absence of a read is the guarantee that a retry cannot
    move the timeout time. The scoring unit that follows still locks the row, so the
    assertion is that no ``clock`` entry appears at all.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, _recording_clock([], BASE))

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE + timedelta(hours=2)))

    assert "clock" not in order
    assert order[0] == "lock"
    assert result.transitioned is False
    assert result.timed_out_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_a_refused_status_reads_no_clock(db, engine):
    """A refusal is decided from persisted state, so no instant is needed."""

    world = seed_world(
        db, status=AttemptStatus.CANCELLED, deadline_at=BASE - timedelta(minutes=1)
    )

    with _trace_ordering(engine) as order:
        with pytest.raises(AttemptNotExpirableError):
            timeout(db, world, _recording_clock(order, BASE))

    assert order == ["lock"]


def test_an_in_progress_attempt_without_a_deadline_reads_no_clock(db, engine):
    """There is no deadline to compare, so there is nothing to measure against."""

    world = seed_world(db, deadline_at=None)

    with _trace_ordering(engine) as order:
        with pytest.raises(InconsistentTimeoutStateError):
            timeout(db, world, _recording_clock(order, BASE))

    assert order == ["lock"]


def test_a_missing_attempt_reads_no_clock(db, engine):
    """The lock read finds nothing, so no instant is ever taken."""

    with _trace_ordering(engine) as order:
        with pytest.raises(AttemptNotFoundError):
            process_attempt_timeout(db, 987654, now_fn=_recording_clock(order, BASE))

    assert order == ["lock"]


# ---------------------------------------------------------------------------
# 2. A future deadline leaves the attempt untouched
# ---------------------------------------------------------------------------


def test_a_future_deadline_leaves_the_attempt_unchanged(db, clock):
    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))

    result = timeout(db, world, clock)

    assert result.status is AttemptStatus.IN_PROGRESS
    assert result.transitioned is False
    assert result.timed_out_at is None
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_a_future_deadline_writes_no_score(db, clock):
    """Nothing is scored while the attempt is still running."""

    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))
    answer(db, world, 0, option_index=0)

    result = timeout(db, world, clock)

    assert result.scoring_applied is False
    assert stored_scores(db, world.attempt.id) == (None, None)


def test_a_future_deadline_does_not_invoke_scoring(db, clock, monkeypatch):
    """Scoring is not even attempted for a running attempt."""

    calls = []

    def _record(db_, attempt_id):
        calls.append(attempt_id)
        raise AssertionError("scoring must not run for a running attempt")

    monkeypatch.setattr(service, "calculate_official_score", _record)

    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))
    timeout(db, world, clock)

    assert calls == []


def test_a_future_deadline_leaves_the_answers_untouched(db, clock):
    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))
    answer(db, world, 0, option_index=1)
    before = answer_snapshot(db, world.attempt.id)

    timeout(db, world, clock)

    assert answer_snapshot(db, world.attempt.id) == before


# ---------------------------------------------------------------------------
# 3. Invalid and non-In Progress statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_non_running_status_is_refused(db, clock, status):
    """Every other lifecycle state is a different ending and is not re-ended."""

    world = seed_world(
        db,
        status=status,
        deadline_at=BASE - timedelta(minutes=5),
        completed_at=BASE - timedelta(minutes=6) if status is AttemptStatus.SUBMITTED else None,
    )

    with pytest.raises(AttemptNotExpirableError):
        timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is status


def test_a_refused_status_does_not_invoke_scoring(db, clock, monkeypatch):
    calls = []

    def _record(db_, attempt_id):
        calls.append(attempt_id)
        raise AssertionError("scoring must not run for a refused attempt")

    monkeypatch.setattr(service, "calculate_official_score", _record)

    world = seed_world(
        db, status=AttemptStatus.SUBMITTED, completed_at=BASE - timedelta(minutes=6)
    )

    with pytest.raises(AttemptNotExpirableError):
        timeout(db, world, clock)

    assert calls == []


def test_a_refused_status_writes_nothing(db, clock):
    """The refusal is not a transition: no timestamp and no score."""

    world = seed_world(
        db,
        status=AttemptStatus.INTERRUPTED,
        deadline_at=BASE - timedelta(minutes=5),
    )

    with pytest.raises(AttemptNotExpirableError):
        timeout(db, world, clock)

    assert stored_completed_at(db, world.attempt.id) is None
    assert stored_scores(db, world.attempt.id) == (None, None)


def test_a_missing_attempt_is_refused(db, clock):
    with pytest.raises(AttemptNotFoundError):
        process_attempt_timeout(db, 987654, now_fn=clock)


def test_an_in_progress_attempt_without_a_deadline_is_refused(db, clock):
    """No deadline is no fact to compare, so nothing is invented."""

    world = seed_world(db, deadline_at=None)

    with pytest.raises(InconsistentTimeoutStateError):
        timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_a_timed_out_attempt_without_a_completion_instant_is_refused(db, clock):
    """A missing instant is not replaced by a fresh one."""

    world = seed_world(
        db,
        status=AttemptStatus.TIMED_OUT,
        deadline_at=BASE - timedelta(minutes=5),
        completed_at=None,
    )

    with pytest.raises(InconsistentTimeoutStateError):
        timeout(db, world, clock)

    assert stored_completed_at(db, world.attempt.id) is None


# ---------------------------------------------------------------------------
# 4. Saved answers survive the timeout
# ---------------------------------------------------------------------------


def test_every_saved_answer_survives_the_timeout(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=2)
    answer(db, world, 2, cleared=True)
    before = answer_snapshot(db, world.attempt.id)

    timeout(db, world, clock)

    assert answer_snapshot(db, world.attempt.id) == before


def test_the_answer_count_is_unchanged_by_the_timeout(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=1)
    answer(db, world, 1, option_index=1)

    timeout(db, world, clock)

    assert len(stored_answers(db, world.attempt.id)) == 2


def test_a_cleared_answer_row_is_preserved_rather_than_deleted(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, cleared=True)

    timeout(db, world, clock)

    rows = stored_answers(db, world.attempt.id)
    assert len(rows) == 1
    assert rows[0].selected_option_id is None


# ---------------------------------------------------------------------------
# 5. Answer changes are rejected after the timeout
# ---------------------------------------------------------------------------


def _auto_save(db, clock, world, *, option_index=1, clear=False):
    """Save an answer through Issue #134's service, using the candidate token."""

    from app.schemas.candidate_answer_submission import (
        CandidateAnswerSubmissionRequest,
    )

    if clear:
        request = CandidateAnswerSubmissionRequest(clear=True)
    else:
        request = CandidateAnswerSubmissionRequest(
            selected_option_id=world.option(0, option_index).id
        )
    return save_candidate_answer(db, TOKEN, request, now_fn=clock)


def test_a_new_answer_is_rejected_after_the_timeout(db, clock):
    """The existing auto-save rule refuses a terminal attempt, unchanged."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    with pytest.raises(AnswerNotWritableError):
        _auto_save(db, clock, world, option_index=1)


def test_an_answer_update_is_rejected_after_the_timeout(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=1)
    timeout(db, world, clock)

    with pytest.raises(AnswerNotWritableError):
        _auto_save(db, clock, world, option_index=2)


def test_an_answer_clear_is_rejected_after_the_timeout(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=1)
    timeout(db, world, clock)

    with pytest.raises(AnswerNotWritableError):
        _auto_save(db, clock, world, clear=True)


def test_a_rejected_answer_change_leaves_the_stored_answer_intact(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=1)
    timeout(db, world, clock)
    before = answer_snapshot(db, world.attempt.id)

    with pytest.raises(AnswerNotWritableError):
        _auto_save(db, clock, world, option_index=2)

    assert answer_snapshot(db, world.attempt.id) == before


def test_an_answer_is_still_writable_before_the_deadline(db, clock):
    """The gate is the status, not the clock: a running attempt still accepts."""

    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))

    _auto_save(db, clock, world, option_index=1)

    assert len(stored_answers(db, world.attempt.id)) == 1


# ---------------------------------------------------------------------------
# 6. Idempotent repeated execution
# ---------------------------------------------------------------------------


def test_a_repeated_run_does_not_transition_again(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    first = timeout(db, world, clock)
    second = timeout(db, world, clock)

    assert first.transitioned is True
    assert second.transitioned is False
    assert second.status is AttemptStatus.TIMED_OUT


def test_a_repeated_run_preserves_the_original_timeout_instant(db, clock):
    """A later run must not move the recorded ending."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    timeout(db, world, clock)
    clock.advance(600)
    second = timeout(db, world, clock)

    assert second.timed_out_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_a_repeated_run_keeps_the_scores_consistent(db, clock):
    """Recomputation is a pure function of persisted state."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    first = timeout(db, world, clock)
    clock.advance(600)
    second = timeout(db, world, clock)

    assert first.official_score == second.official_score
    assert first.max_score == second.max_score
    assert stored_scores(db, world.attempt.id) == (
        first.official_score,
        first.max_score,
    )


def test_a_repeated_run_scores_again_for_the_retry_path(db, clock):
    """Scoring runs on a repeat, which is what a retry after failure needs."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    timeout(db, world, clock)
    second = timeout(db, world, clock)

    assert second.scoring_applied is True


def test_ten_repeated_runs_produce_one_ending(db, clock):
    """Repeated execution is safe: one transition, one instant, one score pair."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    results = []
    for _ in range(10):
        results.append(timeout(db, world, clock))
        clock.advance(30)

    assert [result.transitioned for result in results] == [True] + [False] * 9
    assert {result.timed_out_at for result in results} == {BASE}
    assert len({result.official_score for result in results}) == 1
    assert stored_completed_at(db, world.attempt.id) == BASE


# ---------------------------------------------------------------------------
# 7. Scoring: persistence, failure, and retry
# ---------------------------------------------------------------------------


def test_a_successful_run_persists_both_score_columns(db, clock):
    """FR-25 and FR-28: both columns land on the existing attempt row."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=1)

    result = timeout(db, world, clock)

    official_score, max_score = stored_scores(db, world.attempt.id)
    assert result.scoring_applied is True
    assert official_score == Decimal("10.00")
    assert max_score == Decimal("30.00")
    assert result.official_score == official_score
    assert result.max_score == max_score


def test_a_valid_zero_score_is_distinguishable_from_null(db, clock):
    """A calculated zero is ``0.00``, not ``NULL``.

    The candidate answered every question wrongly, so the official score is a real
    zero. ``NULL`` means "not calculated", and the two must not be confused.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=1)
    answer(db, world, 1, option_index=1)
    answer(db, world, 2, option_index=1)

    result = timeout(db, world, clock)

    official_score, max_score = stored_scores(db, world.attempt.id)
    assert official_score == Decimal("0.00")
    assert official_score is not None
    assert max_score == Decimal("30.00")
    assert result.official_score == Decimal("0.00")


def test_a_scoring_failure_leaves_the_attempt_timed_out(db, clock, monkeypatch):
    """The requirement: a scoring failure cannot undo the timeout."""

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    result = timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == BASE
    assert result.status is AttemptStatus.TIMED_OUT
    assert result.transitioned is True
    assert result.scoring_applied is False


def test_a_scoring_failure_reports_the_error_type_without_raising(db, clock, monkeypatch):
    """The failure is contained and named by class, not by message."""

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    result = timeout(db, world, clock)

    assert result.scoring_error_type == "OperationalError"
    assert result.official_score is None
    assert result.max_score is None


def test_a_scoring_failure_leaves_the_scores_null(db, clock, monkeypatch):
    """Nothing was persisted, so the columns stay "not calculated"."""

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    timeout(db, world, clock)

    assert stored_scores(db, world.attempt.id) == (None, None)


def test_a_retry_after_a_scoring_failure_scores_the_attempt(db, clock, monkeypatch):
    """The retry path: the ending is already durable, so scoring can catch up."""

    original = service.calculate_official_score

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    first = timeout(db, world, clock)
    assert first.scoring_applied is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT

    monkeypatch.setattr(service, "calculate_official_score", original)
    clock.advance(300)
    second = timeout(db, world, clock)

    assert second.scoring_applied is True
    assert second.transitioned is False
    assert stored_scores(db, world.attempt.id) == (
        Decimal("10.00"),
        Decimal("30.00"),
    )


def test_a_retry_after_a_scoring_failure_preserves_the_timeout_instant(
    db, clock, monkeypatch
):
    """The retry scores; it does not re-end the attempt."""

    original = service.calculate_official_score

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    monkeypatch.setattr(service, "calculate_official_score", original)
    clock.advance(3600)
    second = timeout(db, world, clock)

    assert second.timed_out_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


def test_a_domain_scoring_refusal_is_contained_not_raised(db, clock, monkeypatch):
    """Issue #135's own domain errors are contained the same way."""

    from app.services.official_score_calculation import AttemptNotScorableError

    def _refuse(db_, attempt_id):
        raise AttemptNotScorableError("not scorable")

    monkeypatch.setattr(service, "calculate_official_score", _refuse)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    result = timeout(db, world, clock)

    assert result.scoring_applied is False
    assert result.scoring_error_type == "AttemptNotScorableError"
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_an_empty_assignment_is_contained_not_raised(db, clock):
    """A real Issue #135 refusal, not a stub: no assigned questions.

    The attempt is still timed out, because the ending is decided before scoring
    and does not depend on it.
    """

    world = seed_world(
        db, deadline_at=BASE - timedelta(minutes=1), question_count=0
    )

    result = timeout(db, world, clock)

    assert result.scoring_applied is False
    assert result.scoring_error_type == "EmptyQuestionAssignmentError"
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_scores(db, world.attempt.id) == (None, None)


# ---------------------------------------------------------------------------
# 8. Transaction boundaries
# ---------------------------------------------------------------------------


def _record_transactions(db, monkeypatch):
    """Record the commit/rollback calls the service makes on this session.

    The spy is installed on the class, not on the instance. ``Session.commit`` is
    a method, and setting an attribute of the same name on one ``Session`` object
    would shadow it with a plain function that the service's ``db.commit()``
    resolves without binding -- so the call would never reach the real method.
    Patching the class keeps the descriptor protocol intact and the wrapper still
    delegates to the original.
    """

    from sqlalchemy.orm import Session as SessionClass

    events = []
    real_commit = SessionClass.commit
    real_rollback = SessionClass.rollback

    def _commit(self):
        events.append("commit")
        return real_commit(self)

    def _rollback(self):
        events.append("rollback")
        return real_rollback(self)

    monkeypatch.setattr(SessionClass, "commit", _commit)
    monkeypatch.setattr(SessionClass, "rollback", _rollback)

    return events


def test_a_successful_run_commits_twice(db, clock, monkeypatch):
    """Two units of work, two boundaries: the timeout, then the score."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    # Installed after seeding, so the harness's own commit is not counted.
    events = _record_transactions(db, monkeypatch)
    timeout(db, world, clock)

    assert events == ["commit", "commit"]


def test_a_future_deadline_rolls_back_without_committing(db, clock, monkeypatch):
    """A no-op path leaves no open transaction behind."""

    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))

    events = _record_transactions(db, monkeypatch)
    timeout(db, world, clock)

    assert events == ["rollback"]
    assert "commit" not in events


def test_a_repeated_run_commits_the_score_but_not_the_transition(
    db, clock, monkeypatch
):
    """The repeat rolls back the timeout unit and commits the scoring unit."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    events = _record_transactions(db, monkeypatch)
    timeout(db, world, clock)

    assert events == ["rollback", "commit"]


def test_a_scoring_failure_commits_the_timeout_then_rolls_back_the_score(
    db, clock, monkeypatch
):
    """The two boundaries are what keep the timeout durable."""

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    events = _record_transactions(db, monkeypatch)

    timeout(db, world, clock)

    assert events == ["commit", "rollback"]


def test_a_refused_status_rolls_back_without_committing(db, clock, monkeypatch):
    world = seed_world(
        db, status=AttemptStatus.CANCELLED, deadline_at=BASE - timedelta(minutes=1)
    )

    events = _record_transactions(db, monkeypatch)

    with pytest.raises(AttemptNotExpirableError):
        timeout(db, world, clock)

    assert events == ["rollback"]
    assert "commit" not in events


def test_a_persistence_failure_during_the_transition_rolls_back(
    db, clock, monkeypatch
):
    """A failed commit means the ending was not recorded, so scoring must not run."""

    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import Session as SessionClass

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    scoring_calls = []

    def _record(db_, attempt_id):
        scoring_calls.append(attempt_id)
        raise AssertionError("scoring must not run when the ending did not land")

    monkeypatch.setattr(service, "calculate_official_score", _record)

    events = []
    real_rollback = SessionClass.rollback

    def _fail_commit(self):
        raise OperationalError("COMMIT", {}, Exception("commit failed"))

    def _rollback(self):
        events.append("rollback")
        return real_rollback(self)

    monkeypatch.setattr(SessionClass, "commit", _fail_commit)
    monkeypatch.setattr(SessionClass, "rollback", _rollback)

    with pytest.raises(OperationalError):
        timeout(db, world, clock)

    assert events == ["rollback"]
    assert scoring_calls == []


def test_the_session_is_usable_after_a_scoring_failure(db, clock, monkeypatch):
    """The contained failure leaves a clean session for the next caller."""

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    assert db.execute(select(func.count()).select_from(AssessmentAttempt)).scalar_one() == 1


def test_the_service_leaves_no_open_transaction_on_success(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    timeout(db, world, clock)

    assert db.in_transaction() is False


def test_the_service_leaves_no_open_transaction_on_a_future_deadline(db, clock):
    world = seed_world(db, deadline_at=BASE + timedelta(minutes=10))

    timeout(db, world, clock)

    assert db.in_transaction() is False


def test_the_service_leaves_no_open_transaction_on_a_refusal(db, clock):
    world = seed_world(
        db, status=AttemptStatus.SUBMITTED, completed_at=BASE - timedelta(minutes=6)
    )

    with pytest.raises(AttemptNotExpirableError):
        timeout(db, world, clock)

    assert db.in_transaction() is False


def test_the_service_leaves_no_open_transaction_on_a_scoring_failure(
    db, clock, monkeypatch
):
    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    assert db.in_transaction() is False


# ---------------------------------------------------------------------------
# 9. Coordination with an open recording pause (Issue #313)
# ---------------------------------------------------------------------------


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
    db.flush()


def recording_row(db, attempt_id, source, *, status=RecordingStatus.RECORDING):
    """The per-source metadata row a recording source needs to exist.

    ``report_source_recovered`` transitions this row, so a recovery cannot be
    reported for a source that was never initialized.
    """

    db.add(
        RecordingMetadata(
            attempt_id=attempt_id,
            source=source,
            status=status,
            started_at=BASE,
        )
    )
    db.flush()


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_open_recording_pause_does_not_time_out(db, clock, source):
    """FR-23: the timer is paused, so an expired deadline is not yet reached.

    The deadline has passed on the wall clock, but the recording pause has not
    been credited to it yet. Timing the attempt out here would end it against a
    deadline the PRD says is stopped.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, source, started_at=BASE - timedelta(minutes=2))

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_open_recording_pause_writes_no_score(db, clock, monkeypatch):
    """A paused attempt is not scored, because it has not ended."""

    calls = []

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return None

    monkeypatch.setattr(service, "calculate_official_score", spy)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, "webcam", started_at=BASE - timedelta(minutes=2))

    timeout(db, world, clock)

    assert calls == []


def test_an_open_internet_outage_does_not_hold_the_timeout_back(db, clock):
    """Issue #313: connectivity is not a pause, so the deadline still governs."""

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    db.add(
        AttemptEvent(
            attempt_id=world.attempt.id,
            event_type=AttemptEventType.NETWORK_DISCONNECTED,
            occurred_at=BASE - timedelta(minutes=2),
            event_metadata={"source": "internet"},
        )
    )
    db.flush()

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_a_recovered_recording_pause_times_out_against_the_extended_deadline(
    db, clock, monkeypatch
):
    """After recovery the deadline is credited, and the ordinary rule resumes.

    The attempt's base deadline is its server start plus the 25-minute exam
    duration. A 90-second recording pause just before that deadline must move it
    out by exactly 90 seconds, so the attempt is still running at the original
    deadline and ends at the extended one. The recording service reads time
    through its own ``_utc_now``, so that is patched to this test's clock.
    """

    from app.services import recording_interruption as interruption

    monkeypatch.setattr(interruption, "_utc_now", clock)

    base_deadline = BASE + timedelta(minutes=25)
    world = seed_world(db, started_at=BASE, deadline_at=base_deadline)
    recording_row(db, world.attempt.id, "webcam", status=RecordingStatus.INTERRUPTED)

    clock.advance(25 * 60 - 90)
    record_outage(db, world.attempt.id, "webcam", started_at=clock())
    clock.advance(90)

    recovered = report_source_recovered(
        db, world.attempt.id, InterruptionSource.WEBCAM
    )
    assert recovered.deadline_extended_by == 90
    assert stored_deadline(db, world.attempt.id) == base_deadline + timedelta(seconds=90)

    at_original_deadline = timeout(db, world, clock)
    assert at_original_deadline.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS

    clock.advance(90)
    at_extended_deadline = timeout(db, world, clock)
    assert at_extended_deadline.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_a_paused_attempt_reads_no_clock(db, engine):
    """A paused attempt decides from persisted state alone.

    The clock is read on exactly one path: an ``In Progress`` attempt with a
    deadline and no open recording pause. A pause refuses before that comparison,
    so a paused run consumes no clock reading at all -- it cannot measure an
    ending it is not allowed to make.
    """

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, "webcam", started_at=BASE - timedelta(minutes=2))

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE))

    assert "clock" not in order
    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 9a. The cumulative recording budget as a second refusal (Issue #137 / #141)
# ---------------------------------------------------------------------------
#
# The pause check above covers a source that is still down. These tests cover the
# case it does not: every source has recovered, so the attempt is not paused, while
# the attempt-wide union has already passed the 120-second budget. Such an attempt
# has ended by the recording rule and must not be ended as Timed Out instead.
#
# ``get_interruption_state`` reads time through the interruption module's own
# ``_utc_now``, not this service's injected clock, so that clock is patched to the
# test clock in every test here. Without it the union would be measured against real
# time and the assertions would be meaningless.


def _patch_interruption_clock(monkeypatch, clock):
    """Point the interruption service's own clock at this test's clock."""

    from app.services import recording_interruption as interruption

    monkeypatch.setattr(interruption, "_utc_now", clock)


def test_a_recovered_interruption_over_budget_is_not_timed_out(db, clock, monkeypatch):
    """121 seconds of recovered recording outage is over budget, so no timeout.

    The attempt is not paused: the outage has an end event. The budget is what
    refuses it, which is the case the pause check alone cannot catch.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert result.timed_out_at is None
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_over_budget_refusal_does_not_score(db, clock, monkeypatch):
    """Nothing is written, so nothing is scored either."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    result = timeout(db, world, clock)

    assert result.scoring_applied is False
    assert stored_scores(db, world.attempt.id) == (None, None)


def test_an_over_budget_refusal_preserves_the_answers(db, clock, monkeypatch):
    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    before = answer_snapshot(db, world.attempt.id)
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    timeout(db, world, clock)

    assert answer_snapshot(db, world.attempt.id) == before


def test_an_over_budget_refusal_never_writes_interrupted(db, clock, monkeypatch):
    """#137 owns only In Progress -> Timed Out; Interrupted belongs elsewhere."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is not AttemptStatus.INTERRUPTED
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_webcam_and_screen_share_one_cumulative_budget(db, clock, monkeypatch):
    """Two sources of 61 seconds each exceed the shared 120, not two windows.

    Neither source is over budget on its own. The attempt is over budget only
    because the two intervals are summed into one union, which is the approved rule.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=10),
        ended_at=BASE - timedelta(minutes=10) + timedelta(seconds=61),
    )
    record_outage(
        db,
        world.attempt.id,
        "screen",
        started_at=BASE - timedelta(minutes=8),
        ended_at=BASE - timedelta(minutes=8) + timedelta(seconds=61),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_overlapping_intervals_count_once_and_stay_within_budget(
    db, clock, monkeypatch
):
    """Two simultaneous 90-second outages are a 90-second union, not 180.

    Overlapping intervals are merged, so this attempt is inside the budget and the
    ordinary timeout rule applies.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    start = BASE - timedelta(minutes=10)
    for source in ("webcam", "screen"):
        record_outage(
            db,
            world.attempt.id,
            source,
            started_at=start,
            ended_at=start + timedelta(seconds=90),
        )

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_touching_intervals_count_once_and_stay_within_budget(db, clock, monkeypatch):
    """A 60-second outage followed immediately by another is a 120-second union.

    Touching spans merge rather than accumulating, so the union lands exactly on the
    budget and the attempt is still allowed to time out.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    first_start = BASE - timedelta(minutes=10)
    boundary = first_start + timedelta(seconds=60)
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=first_start,
        ended_at=boundary,
    )
    record_outage(
        db,
        world.attempt.id,
        "screen",
        started_at=boundary,
        ended_at=boundary + timedelta(seconds=60),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_exactly_at_the_budget_does_not_block_the_timeout(db, clock, monkeypatch):
    """Exactly 120 seconds is allowed; the boundary is strictly greater.

    The budget guard must not fire here. This is the test that pins the boundary, so
    a ``>=`` regression cannot pass unnoticed.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=120),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == clock.now


def test_one_second_past_the_budget_blocks_the_timeout(db, clock, monkeypatch):
    """121 seconds is the first second that is over budget."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_active_recording_pause_is_still_refused(db, clock, monkeypatch, source):
    """The pre-existing refusal must survive the added condition."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(db, world.attempt.id, source, started_at=BASE - timedelta(seconds=30))

    result = timeout(db, world, clock)

    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_internet_only_outage_does_not_consume_the_budget(db, clock, monkeypatch):
    """Internet is connectivity telemetry: it never pauses and never spends budget.

    A long Internet outage must neither suppress the timeout nor count toward the
    recording union, so the attempt times out normally.
    """

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    db.add(
        AttemptEvent(
            attempt_id=world.attempt.id,
            event_type=AttemptEventType.NETWORK_DISCONNECTED,
            occurred_at=BASE - timedelta(minutes=20),
            event_metadata={"source": "internet"},
        )
    )
    db.commit()

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_a_recovered_internet_outage_does_not_consume_the_budget(
    db, clock, monkeypatch
):
    """A closed Internet interval is excluded from the union as well."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    start = BASE - timedelta(minutes=20)
    db.add(
        AttemptEvent(
            attempt_id=world.attempt.id,
            event_type=AttemptEventType.NETWORK_DISCONNECTED,
            occurred_at=start,
            event_metadata={"source": "internet"},
        )
    )
    db.add(
        AttemptEvent(
            attempt_id=world.attempt.id,
            event_type=AttemptEventType.NETWORK_RESTORED,
            occurred_at=start + timedelta(seconds=600),
            duration_seconds=600,
            event_metadata={"source": "internet"},
        )
    )
    db.commit()

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_an_ordinary_expired_attempt_still_times_out_and_scores(db, clock, monkeypatch):
    """No interruption history at all: the guard must not over-block."""

    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert result.scoring_applied is True
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT
    assert stored_completed_at(db, world.attempt.id) == clock.now
    assert stored_scores(db, world.attempt.id) == (Decimal("10.00"), Decimal("30.00"))


def test_the_interruption_state_is_read_once_per_run(db, clock, monkeypatch):
    """One reading decides both conditions, so they cannot disagree."""

    calls = []
    from app.services import assessment_attempt_timeout as timeout_module

    original = timeout_module.get_interruption_state

    def counted(session, attempt_id):
        calls.append(attempt_id)
        return original(session, attempt_id)

    monkeypatch.setattr(timeout_module, "get_interruption_state", counted)
    _patch_interruption_clock(monkeypatch, clock)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    assert calls == [world.attempt.id]


def test_an_over_budget_refusal_reads_no_clock(db, engine, monkeypatch):
    """The refusal decides from persisted state, like the pause refusal.

    The clock is read on exactly one path: an In Progress attempt with a deadline
    and no recording refusal. An over-budget attempt refuses before that comparison,
    so it consumes no clock reading and cannot measure an ending it may not make.
    """

    from app.services import recording_interruption as interruption

    monkeypatch.setattr(interruption, "_utc_now", lambda: BASE)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    record_outage(
        db,
        world.attempt.id,
        "webcam",
        started_at=BASE - timedelta(minutes=5),
        ended_at=BASE - timedelta(minutes=5) + timedelta(seconds=121),
    )

    with _trace_ordering(engine) as order:
        result = timeout(db, world, _recording_clock(order, BASE))

    assert "clock" not in order
    assert result.transitioned is False
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 10. Privacy
# ---------------------------------------------------------------------------


def _service_log_records(caplog):
    """Only this module's own records, not the scoring service's."""

    return [
        record
        for record in caplog.records
        if record.name == service.__name__
    ]


def test_a_successful_run_logs_no_score_values(db, clock, caplog):
    """Scores are operational data, not log content."""

    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)

    result = timeout(db, world, clock)

    assert result.official_score == Decimal("10.00")
    assert result.max_score == Decimal("30.00")

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "10.00" not in text
    assert "30.00" not in text


def test_a_scoring_failure_logs_no_score_values(db, clock, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    monkeypatch.setattr(service, "calculate_official_score", _failing_scoring)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "10.00" not in text
    assert "30.00" not in text


def test_no_log_record_carries_the_invitation_token(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    timeout(db, world, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert TOKEN not in text


def test_no_log_record_carries_question_or_option_text(db, clock, caplog):
    caplog.set_level(logging.DEBUG)

    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))
    answer(db, world, 0, option_index=0)
    timeout(db, world, clock)

    text = " ".join(record.getMessage() for record in _service_log_records(caplog))
    assert "Question 1" not in text
    assert "option 1" not in text


def test_timeout_finalizes_both_recording_sources_independently(
    db, clock, monkeypatch, tmp_path
):
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    webm = (Path(__file__).parent / "fixtures" / "test-vp9.webm").read_bytes()
    midpoint = len(webm) // 2
    world = seed_world(db, deadline_at=BASE - timedelta(seconds=1))
    recording_row(db, world.attempt.id, "webcam")
    recording_row(db, world.attempt.id, "screen")
    for source in ("webcam", "screen"):
        # Persist out of order; finalization must reconstruct the original WebM.
        persist_chunk(
            attempt_id=world.attempt.id,
            source=source,
            chunk_index=1,
            upload=BytesIO(webm[midpoint:]),
        )
        persist_chunk(
            attempt_id=world.attempt.id,
            source=source,
            chunk_index=0,
            upload=BytesIO(webm[:midpoint]),
        )

    result = timeout(db, world, clock)

    assert result.transitioned is True
    assert result.status is AttemptStatus.TIMED_OUT
    recordings = db.execute(
        select(RecordingMetadata)
        .where(RecordingMetadata.attempt_id == world.attempt.id)
        .order_by(RecordingMetadata.source)
    ).scalars().all()
    assert {row.source: row.status for row in recordings} == {
        "screen": RecordingStatus.COMPLETED,
        "webcam": RecordingStatus.COMPLETED,
    }
    for row in recordings:
        ended_at = row.ended_at
        if ended_at.tzinfo is None or ended_at.utcoffset() is None:
            ended_at = ended_at.replace(tzinfo=timezone.utc)
        assert ended_at == BASE
        assert row.media_type == "video/webm"
        assert row.file_size_bytes == len(webm)
        output = recording_root() / row.storage_reference
        assert output.name == "final.webm"
        assert output.read_bytes() == webm
    assert stored_status(db, world.attempt.id) is AttemptStatus.TIMED_OUT


def test_timeout_rolls_back_if_recording_finalization_fails(db, clock, monkeypatch):
    world = seed_world(db, deadline_at=BASE - timedelta(seconds=1))
    pending = RecordingMetadata(
        attempt_id=world.attempt.id,
        source="webcam",
        status=RecordingStatus.PENDING,
        started_at=BASE,
    )
    db.add(pending)
    db.flush()
    pending_id = pending.id
    db.commit()
    score_calls = []
    monkeypatch.setattr(
        service, "calculate_official_score", lambda *_args: score_calls.append(True)
    )

    with pytest.raises(InconsistentRecordingFinalizationStateError):
        timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None
    assert db.get(RecordingMetadata, pending_id).status is RecordingStatus.PENDING
    assert score_calls == []


def test_timeout_rolls_back_if_finalization_raises_unexpected_error(
    db, clock, monkeypatch
):
    world = seed_world(db, deadline_at=BASE - timedelta(seconds=1))

    def fail_finalization(*_args, **_kwargs):
        raise RuntimeError("unexpected finalization failure")

    monkeypatch.setattr(service, "finalize_attempt_recordings", fail_finalization)

    with pytest.raises(RuntimeError, match="unexpected finalization failure"):
        timeout(db, world, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_the_service_source_logs_no_score_or_answer_field():
    """A structural check: no log call interpolates a score or an answer."""

    import ast

    tree = ast.parse(open(SERVICE_SOURCE, encoding="utf-8").read())

    forbidden = {
        "official_score",
        "max_score",
        "selected_option_id",
        "is_correct",
        "token",
        "token_hash",
        "text",
    }

    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if not isinstance(func.value, ast.Name) or func.value.id != "logger":
            continue
        for argument in node.args:
            for inner in ast.walk(argument):
                if isinstance(inner, ast.Attribute) and inner.attr in forbidden:
                    offenders.append(inner.attr)

    assert offenders == []


def test_the_result_is_not_exposed_through_any_api_module():
    """The result is internal: no route imports this service."""

    import pathlib

    api_root = pathlib.Path(SERVICE_SOURCE).resolve().parents[1] / "api"
    offenders = []

    for path in api_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "assessment_attempt_timeout" in text:
            offenders.append(str(path))

    assert offenders == []
