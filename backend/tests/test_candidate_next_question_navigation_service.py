"""Issue #130: candidate next-question navigation service tests (FR-05, FR-06, FR-17, FR-22, FR-23).

What this suite pins
--------------------
* Advancement moves the persisted position by exactly one, and only forward.
* The persisted, randomized order is the sole authority for what sits where. No
  live question-bank or template row is read, and no order is regenerated.
* An unanswered current question does not block navigation: answers and
  navigation are independent, which is what FR-19 requires.
* Every ``CandidateAnswer`` row survives navigation untouched.
* A previous question cannot be reopened, because the position only increases.
* The final question refuses advancement instead of being pushed past the end.
* Non-``In Progress`` attempts, missing positions, and unusable order rows fail
  closed and write nothing.
* Each individual interruption (internet, webcam, screen sharing), overlapping
  interruptions, and recovery behave as the approved clarification requires.
* Concurrent and repeated advancement: a racing duplicate cannot advance twice,
  and a sequential retry is documented as a separate, real advance rather than
  claimed to be idempotent.
* Transaction ownership: the service never commits, rolls back, or begins, and a
  refused navigation leaves no pending change behind.

Isolation
---------
Every test runs on its own in-memory SQLite database built from the real ORM
metadata. ``DATABASE_URL`` is required by ``app.core.config`` at import time, so
this module sets a syntactically valid but deliberately unreachable PostgreSQL
URL *before* anything imports the app. No PostgreSQL server is contacted, no
migration runs, and the developer database is never opened.

The clock is patched, not trusted. ``navigate_to_next_question`` reads
``candidate_next_question_navigation._utc_now``, Issue #85's validator reads
``invitation_validation._utc_now``, and Issue #140's interruption read reads
``recording_interruption._utc_now``; all three are pinned so the deadline
comparison and the interruption budget are deterministic.
"""

import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. The host
# is loopback and the port is the discard port, so a stray connection attempt is
# refused immediately instead of reaching anything real.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue130:issue130@127.0.0.1:1/issue130_test_unused"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

import logging  # noqa: E402
import threading  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import MetaData, Table, Column, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.types import BigInteger, INTEGER  # noqa: E402

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.candidate import Candidate  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.models.exam_invitation_question import ExamInvitationQuestion  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.recording_metadata import RecordingMetadata  # noqa: E402
from app.services import candidate_next_question_navigation as navigation_service  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services.candidate_next_question_navigation import (  # noqa: E402
    ConcurrentNavigationError,
    CurrentQuestionUnavailableError,
    InvalidCurrentPositionError,
    NavigationNotPermittedError,
    NextQuestionUnavailableError,
    navigate_to_next_question,
)
from app.services.invitation_token import hash_invitation_token  # noqa: E402

BASE = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
TOKEN = "issue130-navigation-token-value"
SERVICE_SOURCE = navigation_service.__file__


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _table_from(model, metadata):
    """Build a SQLite table from the ORM's own columns.

    ``id`` is declared ``INTEGER`` because SQLite only autoincrements an
    ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    without a generated value on this dialect.

    Foreign keys are not carried over: a ``ForeignKeyConstraint`` is already
    bound to the original table's columns and cannot be re-parented. This suite
    does not depend on them, because navigation writes only the attempt's own
    position and never inserts a row whose parent must exist.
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
        if constraint.__class__.__name__ not in ("PrimaryKeyConstraint", "ForeignKeyConstraint")
    ]
    return Table(model.__tablename__, metadata, *columns, *constraints)


def _create_schema(eng):
    """Create every table this suite needs on the given engine.

    ``attempt_events.event_metadata`` declares a PostgreSQL server default of
    ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
    duration of the create and restored in ``finally``, so the model metadata is
    left exactly as declared.
    """

    metadata = MetaData()

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    metadata_column.server_default = None
    try:
        with eng.begin() as connection:
            _table_from(Candidate, metadata).create(connection)
            _table_from(Exam, metadata).create(connection)
            _table_from(ExamInvitation, metadata).create(connection)
            _table_from(AssessmentAttempt, metadata).create(connection)
            _table_from(ExamQuestion, metadata).create(connection)
            _table_from(ExamQuestionOption, metadata).create(connection)
            _table_from(ExamInvitationQuestion, metadata).create(connection)
            _table_from(AttemptQuestionOrder, metadata).create(connection)
            _table_from(CandidateAnswer, metadata).create(connection)
            # Issue #140's interruption read joins the recording metadata row, so
            # the table must exist even when a test seeds no recording state.
            _table_from(RecordingMetadata, metadata).create(connection)
            _table_from(AttemptEvent, metadata).create(connection)
    finally:
        metadata_column.server_default = original_default


@pytest.fixture
def engine():
    """In-memory SQLite with the real ORM column definitions."""

    eng = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(eng)

    yield eng
    eng.dispose()


@pytest.fixture
def file_engine(tmp_path):
    """A file-backed SQLite database, so two sessions are genuinely separate.

    The in-memory engine above shares one connection through ``StaticPool``, which
    means a second session sees the first session's uncommitted work. That is fine
    for everything else in this suite, but it cannot demonstrate commit ownership,
    because there is no isolation to observe. A file database gives each session
    its own connection, so "uncommitted" and "committed" are distinguishable.
    """

    eng = create_engine(
        f"sqlite+pysqlite:///{tmp_path / 'issue130.db'}",
        connect_args={"check_same_thread": False},
    )
    _create_schema(eng)

    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session that keeps loaded values readable after flush."""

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
def clock(monkeypatch):
    """Pin every clock the call path reads."""

    pinned = Clock(BASE)
    monkeypatch.setattr(navigation_service, "_utc_now", pinned)
    monkeypatch.setattr(validation_service, "_utc_now", pinned)
    monkeypatch.setattr(interruption_service, "_utc_now", pinned)
    return pinned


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
    by_position: dict = field(default_factory=dict)

    def question_at(self, position: int) -> ExamQuestion:
        """The question the persisted order places at this one-based position."""

        return self.by_position[position]

    def option_at(self, position: int, option_index: int) -> ExamQuestionOption:
        """An option of the question the persisted order places at this position."""

        return self.options[self.question_at(position).id][option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    question_count=3,
    assigned_count=None,
    options_per_question=3,
    token=TOKEN,
    started_at=BASE,
    deadline_at=BASE + timedelta(minutes=20),
    expires_at=BASE + timedelta(days=1),
    exam_name="Issue 130 exam",
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    ``question_count`` questions are copied onto the exam and selected for the
    invitation. ``assigned_count`` of them (default: all) are then placed in the
    attempt's persisted order, so a test can leave a question selected but
    unassigned.

    The order rows are written in reverse question order on purpose. A service
    that ignored the persisted order and used insertion order, id order, or a
    freshly generated order would then produce a different "next" question, which
    is what makes the order-authority tests meaningful.
    """

    if assigned_count is None:
        assigned_count = question_count

    candidate = Candidate(
        first_name="Sara", last_name="Ahmadi", email="sara@example.test"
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

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=started_at,
        deadline_at=deadline_at,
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

    # Reverse order: position 1 gets the last question, so persisted order and
    # insertion order disagree.
    for order_index in range(assigned_count):
        source_index = assigned_count - 1 - order_index
        row = AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=world.questions[source_index].id,
            position=order_index + 1,
        )
        db.add(row)
        world.order.append(row)
        world.by_position[order_index + 1] = world.questions[source_index]
    db.flush()

    return world


def store_answer(db, world, position, option_index=0, *, submitted_at=BASE):
    """Persist one answer for the question at a position, as Issue #128 would."""

    question = world.question_at(position)
    option = world.options[question.id][option_index]
    answer = CandidateAnswer(
        attempt_id=world.attempt.id,
        exam_question_id=question.id,
        selected_option_id=option.id,
        submitted_at=submitted_at,
    )
    db.add(answer)
    db.flush()
    return answer


def stored_answers(db, attempt_id):
    """Every persisted answer for the attempt, ordered by question id."""

    return list(
        db.scalars(
            select(CandidateAnswer)
            .where(CandidateAnswer.attempt_id == attempt_id)
            .order_by(CandidateAnswer.exam_question_id)
        )
    )


def order_rows(db, attempt_id):
    """Every persisted order row for the attempt, ordered by position."""

    return list(
        db.scalars(
            select(AttemptQuestionOrder)
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        )
    )


def event_rows(db, attempt_id):
    """Every attempt event for the attempt."""

    return list(
        db.scalars(select(AttemptEvent).where(AttemptEvent.attempt_id == attempt_id))
    )


def persisted_position(db, attempt_id):
    """The position as stored, read through a fresh query rather than the identity map."""

    return db.execute(
        select(AssessmentAttempt.current_question_position).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one()


def _position_or_none(db, attempt_id):
    """The stored position, or ``None`` when the row is not visible to this session.

    Used only by the isolation test: an uncommitted insert is invisible to another
    connection, so the row may legitimately be absent rather than holding an old
    value.
    """

    return db.execute(
        select(AssessmentAttempt.current_question_position).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one_or_none()


def navigate(db, world, *, token=TOKEN, clock=None):
    """Call the service the way a route would: same session, no commit."""

    return navigate_to_next_question(db, token, now_fn=clock)


def add_outage(db, attempt, source, *, started_at=BASE):
    """Open an outage for one signal, using only approved event values."""

    event_type = {
        "webcam": AttemptEventType.CAMERA_STOPPED,
        "screen": AttemptEventType.SCREEN_SHARE_STOPPED,
        "internet": AttemptEventType.NETWORK_DISCONNECTED,
    }[source]

    db.add(
        AttemptEvent(
            attempt_id=attempt.id,
            event_type=event_type,
            occurred_at=started_at,
            event_metadata={"source": source},
        )
    )
    db.commit()


def close_outage(db, attempt, source, *, ended_at):
    """Close an outage for one signal.

    Webcam and screen share ``RecordingGap`` and are told apart by the ``source``
    metadata key, which is exactly how Issue #140 pairs them.
    """

    event_type = (
        AttemptEventType.NETWORK_RESTORED
        if source == "internet"
        else AttemptEventType.RECORDING_GAP
    )

    db.add(
        AttemptEvent(
            attempt_id=attempt.id,
            event_type=event_type,
            occurred_at=ended_at,
            event_metadata={"source": source},
        )
    )
    db.commit()

# ---------------------------------------------------------------------------
# Normal advancement
# ---------------------------------------------------------------------------


def test_navigation_advances_exactly_one_position(db, clock):
    """One Next moves the persisted position from 1 to 2, and no further."""

    world = seed_world(db, position=1, question_count=3)

    result = navigate(db, world, clock=clock)

    assert result.position == 2
    assert result.is_final is False
    assert persisted_position(db, world.attempt.id) == 2


def test_navigation_returns_the_attempt_it_advanced(db, clock):
    """The result names the attempt, so a caller can correlate its own request."""

    world = seed_world(db, position=1, question_count=3)

    result = navigate(db, world, clock=clock)

    assert result.attempt_id == world.attempt.id


def test_two_consecutive_navigations_advance_two_positions(db, clock):
    """Repeated legitimate navigation walks the order one step at a time."""

    world = seed_world(db, position=1, question_count=3)

    first = navigate(db, world, clock=clock)
    second = navigate(db, world, clock=clock)

    assert (first.position, second.position) == (2, 3)
    assert persisted_position(db, world.attempt.id) == 3


def test_navigation_does_not_change_the_attempt_status(db, clock):
    """Advancing is not a lifecycle transition; the attempt stays In Progress."""

    world = seed_world(db, position=1, question_count=3)

    navigate(db, world, clock=clock)

    db.refresh(world.attempt)
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


def test_navigation_does_not_change_the_attempt_clocks(db, clock):
    """A navigation is not a start or an end, so the server instants are untouched.

    SQLite returns naive datetimes, so the comparison is on the instant rather
    than on tzinfo.
    """

    world = seed_world(db, position=1, question_count=3)
    before_started = world.attempt.started_at.replace(tzinfo=None)
    before_deadline = world.attempt.deadline_at.replace(tzinfo=None)

    navigate(db, world, clock=clock)

    db.refresh(world.attempt)
    assert world.attempt.started_at.replace(tzinfo=None) == before_started
    assert world.attempt.deadline_at.replace(tzinfo=None) == before_deadline


# ---------------------------------------------------------------------------
# Persisted randomized order is the authority
# ---------------------------------------------------------------------------


def test_navigation_follows_the_persisted_order_not_insertion_order(db, clock):
    """The order rows decide what is next, not the order questions were created in.

    ``seed_world`` writes the order in reverse, so a service that used insertion
    order or id order would land on a different question.
    """

    world = seed_world(db, position=1, question_count=3)

    first_question = world.question_at(1)
    expected_next = world.question_at(2)

    # The persisted order genuinely disagrees with insertion order: position 1
    # holds the last-created question.
    assert first_question.id != world.questions[0].id
    assert first_question.id == world.questions[2].id

    navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 2
    rows = order_rows(db, world.attempt.id)
    assert rows[1].exam_question_id == expected_next.id


def test_navigation_never_regenerates_the_order(db, clock):
    """The order rows are byte-identical before and after a navigation."""

    world = seed_world(db, position=1, question_count=3)
    before = [(r.position, r.exam_question_id) for r in order_rows(db, world.attempt.id)]

    navigate(db, world, clock=clock)

    after = [(r.position, r.exam_question_id) for r in order_rows(db, world.attempt.id)]
    assert after == before


def test_navigation_does_not_add_or_remove_order_rows(db, clock):
    """Navigation moves a pointer; it does not restructure the attempt's order."""

    world = seed_world(db, position=1, question_count=3)
    before = len(order_rows(db, world.attempt.id))

    navigate(db, world, clock=clock)

    assert len(order_rows(db, world.attempt.id)) == before


def test_navigation_does_not_read_the_question_bank(db, engine, clock):
    """No live template row is consulted to decide where the candidate goes.

    The statements the call actually executes are captured, and none of them may
    read ``exam_questions``. The order rows are the only authority for what sits at
    a position, so a service that resolved the next question through the bank
    would show up here as a ``FROM exam_questions`` statement.
    """

    world = seed_world(db, position=1, question_count=3)

    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    try:
        result = navigate(db, world, clock=clock)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert result.position == 2
    assert statements, "the call should have executed at least one statement"
    assert not any("exam_questions" in s for s in statements), (
        "navigation must not read the question bank: "
        + "; ".join(s for s in statements if "exam_questions" in s)
    )


# ---------------------------------------------------------------------------
# Answers are independent of navigation
# ---------------------------------------------------------------------------


def test_an_unanswered_current_question_does_not_block_navigation(db, clock):
    """FR-19: answers are saved on selection, so Next does not require one."""

    world = seed_world(db, position=1, question_count=3)
    assert stored_answers(db, world.attempt.id) == []

    result = navigate(db, world, clock=clock)

    assert result.position == 2


def test_existing_answers_survive_navigation_unchanged(db, clock):
    """Every persisted answer keeps its question link, option, and instant."""

    world = seed_world(db, position=1, question_count=3)
    store_answer(db, world, 1, option_index=1)
    store_answer(db, world, 2, option_index=2)

    before = [
        (a.exam_question_id, a.selected_option_id, a.submitted_at)
        for a in stored_answers(db, world.attempt.id)
    ]

    navigate(db, world, clock=clock)

    after = [
        (a.exam_question_id, a.selected_option_id, a.submitted_at)
        for a in stored_answers(db, world.attempt.id)
    ]
    assert after == before


def test_navigation_does_not_create_an_answer(db, clock):
    """Advancing is not answering: no answer row appears as a side effect."""

    world = seed_world(db, position=1, question_count=3)

    navigate(db, world, clock=clock)

    assert stored_answers(db, world.attempt.id) == []


def test_navigation_does_not_delete_an_answer(db, clock):
    """A saved answer is FR-19 evidence and is never removed by moving forward."""

    world = seed_world(db, position=1, question_count=3)
    store_answer(db, world, 1)

    navigate(db, world, clock=clock)

    assert len(stored_answers(db, world.attempt.id)) == 1


def test_navigation_does_not_write_an_attempt_event(db, clock):
    """Navigation records no event; the event table is Issue #140's and #133's."""

    world = seed_world(db, position=1, question_count=3)
    before = len(event_rows(db, world.attempt.id))

    navigate(db, world, clock=clock)

    assert len(event_rows(db, world.attempt.id)) == before


# ---------------------------------------------------------------------------
# One-way navigation
# ---------------------------------------------------------------------------


def test_a_previous_question_cannot_be_reopened(db, clock):
    """FR-06: the position only increases, so there is no operation that goes back."""

    world = seed_world(db, position=1, question_count=3)

    navigate(db, world, clock=clock)
    assert persisted_position(db, world.attempt.id) == 2

    navigate(db, world, clock=clock)
    assert persisted_position(db, world.attempt.id) == 3

    # There is no "back" entry point at all: the service exposes one function
    # and it only ever adds one.
    assert not hasattr(navigation_service, "navigate_to_previous_question")


def test_navigation_never_decreases_the_position(db, clock):
    """Across a full walk of the order, the position is monotonically increasing."""

    world = seed_world(db, position=1, question_count=3)

    seen = [persisted_position(db, world.attempt.id)]
    for _ in range(2):
        navigate(db, world, clock=clock)
        seen.append(persisted_position(db, world.attempt.id))

    assert seen == [1, 2, 3]
    assert seen == sorted(seen)


# ---------------------------------------------------------------------------
# Final question
# ---------------------------------------------------------------------------


def test_the_final_question_refuses_advancement(db, clock):
    """There is no position after the last one, so the call is refused."""

    world = seed_world(db, position=3, question_count=3)

    with pytest.raises(NextQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 3


def test_the_final_question_is_reported_on_arrival(db, clock):
    """Arriving at the last position reports it, so a client can offer Submit."""

    world = seed_world(db, position=2, question_count=3)

    result = navigate(db, world, clock=clock)

    assert result.position == 3
    assert result.is_final is True


def test_a_refused_final_advance_writes_nothing(db, clock):
    """The refusal leaves the attempt exactly where it was, including its answers."""

    world = seed_world(db, position=3, question_count=3)
    store_answer(db, world, 3)
    before = [(a.exam_question_id, a.selected_option_id) for a in stored_answers(db, world.attempt.id)]

    with pytest.raises(NextQuestionUnavailableError):
        navigate(db, world, clock=clock)

    after = [(a.exam_question_id, a.selected_option_id) for a in stored_answers(db, world.attempt.id)]
    assert after == before
    assert persisted_position(db, world.attempt.id) == 3


def test_a_single_question_attempt_is_immediately_final(db, clock):
    """With one assigned question, position 1 is already the end."""

    world = seed_world(db, position=1, question_count=1)

    with pytest.raises(NextQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


# ---------------------------------------------------------------------------
# Invalid and missing relationships
# ---------------------------------------------------------------------------


def test_an_unknown_token_is_refused(db, clock):
    """A token that resolves to nothing cannot advance anything."""

    world = seed_world(db, position=1, question_count=3)

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, token="not-a-real-token-value-at-all", clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_a_null_position_is_refused_rather_than_defaulted(db, clock):
    """A NULL position means the candidate was never placed, so there is no next."""

    world = seed_world(db, position=None, question_count=3)

    with pytest.raises(InvalidCurrentPositionError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) is None


def test_a_position_beyond_the_order_is_refused(db, clock):
    """A running attempt sitting off the end of its own order is inconsistent."""

    world = seed_world(db, position=5, question_count=3)

    with pytest.raises(CurrentQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 5


def test_a_position_the_order_does_not_cover_is_refused(db, clock):
    """A question selected for the invitation but never assigned is unreachable."""

    world = seed_world(db, position=3, question_count=3, assigned_count=2)

    with pytest.raises(CurrentQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 3


def test_an_attempt_with_no_order_at_all_is_refused(db, clock):
    """No order rows means no position resolves, and nothing is advanced."""

    world = seed_world(db, position=1, question_count=2, assigned_count=0)

    with pytest.raises(CurrentQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_a_deleted_attempt_is_refused(db, clock):
    """An attempt that no longer exists cannot be advanced."""

    world = seed_world(db, position=1, question_count=3)
    attempt_id = world.attempt.id

    # Detach the dependent rows first so the delete is not blocked by a foreign
    # key; the attempt itself is what the service must fail to resolve.
    for row in order_rows(db, attempt_id):
        db.delete(row)
    for answer in stored_answers(db, attempt_id):
        db.delete(answer)
    db.delete(world.attempt)
    db.flush()

    with pytest.raises(NavigationNotPermittedError):
        navigate_to_next_question(db, TOKEN, now_fn=clock)

    assert (
        db.execute(
            select(AssessmentAttempt.current_question_position).where(
                AssessmentAttempt.id == attempt_id
            )
        ).scalar_one_or_none()
        is None
    )


# ---------------------------------------------------------------------------
# Lifecycle gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.CANCELLED,
        AttemptStatus.INTERRUPTED,
    ],
)
def test_a_non_in_progress_attempt_cannot_navigate(db, clock, status):
    """FR-22: a terminal or unstarted attempt accepts no further navigation."""

    world = seed_world(db, status=status, position=1, question_count=3)

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_a_running_attempt_past_its_deadline_cannot_navigate(db, clock):
    """Issue #85 refuses a running attempt whose own deadline has passed."""

    world = seed_world(
        db,
        position=1,
        question_count=3,
        started_at=BASE - timedelta(minutes=30),
        deadline_at=BASE - timedelta(minutes=1),
    )

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_a_running_attempt_within_its_deadline_can_navigate(db, clock):
    """The same attempt one minute earlier is still eligible, so the gate is the clock."""

    world = seed_world(
        db,
        position=1,
        question_count=3,
        started_at=BASE - timedelta(minutes=10),
        deadline_at=BASE + timedelta(minutes=10),
    )

    result = navigate(db, world, clock=clock)

    assert result.position == 2


def test_an_expired_invitation_cannot_navigate(db, clock):
    """An invitation past its own expiry is refused by Issue #85.

    Issue #85 evaluates a running attempt against its own attempt deadline first,
    and only falls back to the invitation and exam window when that deadline is
    absent. An expired invitation is therefore pinned here with no attempt
    deadline, so the expiry branch is the one actually exercised.
    """

    world = seed_world(
        db,
        position=1,
        question_count=3,
        deadline_at=None,
        expires_at=BASE - timedelta(minutes=1),
    )

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


# ---------------------------------------------------------------------------
# Interruption gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_each_individual_interruption_blocks_navigation(db, clock, source):
    """FR-23: while a recording source is down, the candidate cannot advance."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, source, started_at=BASE)

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_an_open_internet_outage_does_not_block_navigation(db, clock):
    """Issue #313: connectivity is not a timer pause, so it does not block."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, "internet", started_at=BASE)

    result = navigate(db, world, clock=clock)

    assert result.position == 2


def test_overlapping_recording_interruptions_block_navigation(db, clock):
    """Two simultaneous recording outages are still one refusal."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    add_outage(db, world.attempt, "screen", started_at=BASE)

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_navigation_resumes_after_every_recording_source_recovers(db, clock):
    """Once all recording sources are healthy again, the attempt can advance."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    add_outage(db, world.attempt, "screen", started_at=BASE)

    clock.advance(10)
    close_outage(db, world.attempt, "webcam", ended_at=clock())
    close_outage(db, world.attempt, "screen", ended_at=clock())

    result = navigate(db, world, clock=clock)

    assert result.position == 2


def test_one_recovered_source_does_not_unblock_another(db, clock):
    """Recovery is per source: closing the camera gap leaves the screen down."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    add_outage(db, world.attempt, "screen", started_at=BASE)

    clock.advance(10)
    close_outage(db, world.attempt, "webcam", ended_at=clock())

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


def test_a_blocked_navigation_does_not_consume_the_interruption_budget(db, clock):
    """A refused navigation writes no event, so it cannot extend the outage."""

    world = seed_world(db, position=1, question_count=3)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    before = len(event_rows(db, world.attempt.id))

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert len(event_rows(db, world.attempt.id)) == before


def test_an_interruption_does_not_change_the_position(db, clock):
    """The refusal is total: not even a partial write reaches the attempt."""

    world = seed_world(db, position=2, question_count=3)
    add_outage(db, world.attempt, "screen", started_at=BASE)

    with pytest.raises(NavigationNotPermittedError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 2


# ---------------------------------------------------------------------------
# Concurrency and duplicate requests
# ---------------------------------------------------------------------------


def test_a_stale_position_cannot_advance_twice(db, clock):
    """The compare-and-swap refuses a write aimed at a position already left.

    This is the core of the concurrency guarantee: a second request that read
    position 1 cannot land once the attempt is on position 2, so a duplicated
    Next cannot skip a question.
    """

    world = seed_world(db, position=1, question_count=3)

    first = navigate(db, world, clock=clock)
    assert first.position == 2

    # Simulate the losing request of a race: it still believes the attempt is on
    # position 1 and tries to write 2.
    applied = navigation_service._advance_position(db, world.attempt.id, 1)

    assert applied is False
    assert persisted_position(db, world.attempt.id) == 2


def test_the_conditional_update_lands_exactly_once(db, clock):
    """Of two attempts to move from the same position, exactly one succeeds."""

    world = seed_world(db, position=1, question_count=3)

    first = navigation_service._advance_position(db, world.attempt.id, 1)
    second = navigation_service._advance_position(db, world.attempt.id, 1)

    assert (first, second) == (True, False)
    assert persisted_position(db, world.attempt.id) == 2


def test_the_conditional_update_cannot_skip_a_position(db, clock):
    """The assignment is derived from the observed position, so it moves by one.

    A caller cannot ask for position 3 from position 1: the statement writes
    ``from_position + 1``, so the only reachable value is the next one.
    """

    world = seed_world(db, position=1, question_count=3)

    navigation_service._advance_position(db, world.attempt.id, 1)

    assert persisted_position(db, world.attempt.id) == 2


def test_a_terminal_attempt_cannot_be_advanced_by_a_stale_update(db, clock):
    """The status is part of the predicate, so a stale request cannot revive a write."""

    world = seed_world(db, position=1, question_count=3)
    world.attempt.status = AttemptStatus.SUBMITTED
    db.flush()

    applied = navigation_service._advance_position(db, world.attempt.id, 1)

    assert applied is False
    assert persisted_position(db, world.attempt.id) == 1


def test_a_sequential_retry_is_a_real_second_advance(db, clock):
    """Documented limit: a retried Next after a commit legitimately advances again.

    The compare-and-swap makes a *concurrent* duplicate safe. It does not make a
    *sequential* retry idempotent, because the server cannot tell a resend from a
    genuine second navigation without a persisted idempotency key or a
    client-supplied expected position. Neither exists, so this test pins the
    actual behaviour rather than claiming protection that is not there.
    """

    world = seed_world(db, position=1, question_count=3)

    first = navigate(db, world, clock=clock)
    second = navigate(db, world, clock=clock)

    assert first.position == 2
    assert second.position == 3
    assert persisted_position(db, world.attempt.id) == 3


def test_concurrent_navigation_error_is_reported_when_the_cas_loses(db, clock, monkeypatch):
    """The service surfaces a lost race as its own refusal, not a silent success."""

    world = seed_world(db, position=1, question_count=3)

    # Force the write to lose, as a racing request would.
    monkeypatch.setattr(
        navigation_service, "_advance_position", lambda *a, **k: False
    )

    with pytest.raises(ConcurrentNavigationError):
        navigate(db, world, clock=clock)

    assert persisted_position(db, world.attempt.id) == 1


# ---------------------------------------------------------------------------
# Transaction ownership
# ---------------------------------------------------------------------------


def test_the_service_never_commits_rolls_back_or_begins():
    """The caller owns the transaction; the service source contains no such call."""

    source = open(SERVICE_SOURCE, encoding="utf-8").read()

    assert "db.commit()" not in source
    assert "db.rollback()" not in source
    assert "db.begin()" not in source


def test_the_service_does_not_commit_through_a_mock(db, clock):
    """Behavioural check: the session's commit and rollback are never invoked."""

    world = seed_world(db, position=1, question_count=3)

    calls = []
    original_commit = db.commit
    original_rollback = db.rollback

    db.commit = lambda *a, **k: calls.append("commit")
    db.rollback = lambda *a, **k: calls.append("rollback")
    try:
        navigate(db, world, clock=clock)
    finally:
        db.commit = original_commit
        db.rollback = original_rollback

    assert calls == []


def test_a_refused_navigation_leaves_no_pending_change(db, clock):
    """After a refusal the session holds nothing that a later flush would write."""

    world = seed_world(db, position=3, question_count=3)

    with pytest.raises(NextQuestionUnavailableError):
        navigate(db, world, clock=clock)

    assert not db.new
    assert not db.dirty
    assert persisted_position(db, world.attempt.id) == 3


def test_a_successful_navigation_leaves_no_pending_change(db, clock):
    """The conditional update is executed immediately, not queued for a flush."""

    world = seed_world(db, position=1, question_count=3)

    navigate(db, world, clock=clock)

    assert not db.new
    assert not db.dirty


def test_the_advance_is_visible_to_a_separate_session(file_engine, clock):
    """The write reaches the database, not just the session's identity map."""

    with Session(file_engine, expire_on_commit=False) as db:
        world = seed_world(db, position=1, question_count=3)
        attempt_id = world.attempt.id

        navigate(db, world, clock=clock)
        db.commit()

    with Session(file_engine, expire_on_commit=False) as other:
        assert persisted_position(other, attempt_id) == 2


def test_an_uncommitted_advance_is_not_visible_until_the_caller_commits(file_engine, clock):
    """The service does not commit, so a separate session sees the old value.

    This is the positive proof that commit belongs to the caller. The file-backed
    database gives each session its own connection, so the second session observes
    real isolation. While the caller has not committed, the separate connection
    either sees the old position or is held off by the write lock; either way it
    cannot see the new one. After the caller commits, it sees the advance.
    """

    with Session(file_engine, expire_on_commit=False) as db:
        world = seed_world(db, position=1, question_count=3)
        attempt_id = world.attempt.id

        navigate(db, world, clock=clock)

        with Session(file_engine, expire_on_commit=False) as other:
            observed = _position_or_none(other, attempt_id)
            assert observed != 2, "the uncommitted advance must not be visible"

        db.commit()

    with Session(file_engine, expire_on_commit=False) as other:
        assert persisted_position(other, attempt_id) == 2


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def test_the_log_line_carries_no_token_and_no_question_text(db, clock, caplog):
    """NFR-08: the log names the attempt and the positions, nothing else."""

    world = seed_world(db, position=1, question_count=3)

    with caplog.at_level(logging.INFO, logger=navigation_service.__name__):
        navigate(db, world, clock=clock)

    records = [r for r in caplog.records if r.name == navigation_service.__name__]
    assert records, "the service should log one line per successful navigation"

    combined = " ".join(r.getMessage() for r in records)
    assert TOKEN not in combined
    assert "Question 1" not in combined
    assert "option" not in combined.lower()
    assert str(world.attempt.id) in combined


def test_a_refused_navigation_logs_nothing(db, clock, caplog):
    """A refusal is not a success, so no success line is emitted."""

    world = seed_world(db, position=3, question_count=3)

    with caplog.at_level(logging.INFO, logger=navigation_service.__name__):
        with pytest.raises(NextQuestionUnavailableError):
            navigate(db, world, clock=clock)

    records = [r for r in caplog.records if r.name == navigation_service.__name__]
    assert records == []

# ---------------------------------------------------------------------------
# Service-level concurrency: two real requests against one attempt
# ---------------------------------------------------------------------------


def _run_two_navigations(file_engine, attempt_id, clock):
    """Drive two real service calls against one attempt from two sessions.

    Both workers resolve the token and capture the position before either is
    released, so they hold the same pre-race value. They are released together and
    then race through the locked resolution and the conditional update.

    Returns a list of ``("ok", result)`` / ``("error", exception)`` tuples, one per
    worker, plus nothing else: the caller asserts on the outcome.
    """

    barrier = threading.Barrier(2, timeout=30)
    outcomes = []
    guard = threading.Lock()

    original_capture = navigation_service._capture_position

    def coordinated_capture(db, attempt_id_arg):
        # Every worker captures its position, then waits for the other. This is
        # what guarantees both hold the same initial position before either can
        # complete an advancement.
        position = original_capture(db, attempt_id_arg)
        barrier.wait()
        return position

    def worker():
        try:
            with Session(file_engine, expire_on_commit=False) as session:
                result = navigate_to_next_question(
                    session, TOKEN, now_fn=clock
                )
                session.commit()
                with guard:
                    outcomes.append(("ok", result))
        except BaseException as exc:  # noqa: BLE001 - recorded, then asserted
            with guard:
                outcomes.append(("error", exc))

    original = navigation_service._capture_position
    navigation_service._capture_position = coordinated_capture
    try:
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        assert not any(t.is_alive() for t in threads), "a worker did not finish"
    finally:
        navigation_service._capture_position = original

    assert len(outcomes) == 2, f"expected two outcomes, got {outcomes}"
    return outcomes


def test_two_concurrent_navigations_advance_exactly_once(file_engine, clock):
    """Two real requests against one attempt: one advances, one is refused.

    This exercises the public service function through two separate sessions, not
    the conditional update in isolation. Both requests capture the same initial
    position before either proceeds, which is the race the compare-and-swap exists
    to resolve.

    Scope of the evidence: this is a SQLite smoke test. It does not prove
    PostgreSQL ``FOR UPDATE`` lock blocking. SQLite treats ``FOR UPDATE`` as a
    no-op, so no lock contention occurs here and the threads are not serialized by
    a row lock the way two PostgreSQL backends would be. The test passes for the
    same reason it passes against a deliberately broken post-lock read, so it
    cannot distinguish correct lock ordering from incorrect lock ordering. It is
    kept as a cheap end-to-end check that two real calls against one attempt leave
    the position one step forward.

    The guarantee itself is carried by
    ``test_a_request_holding_a_stale_position_cannot_advance``, which reproduces
    the PostgreSQL interleaving deterministically and does fail against the
    pre-fix ordering.
    """

    with Session(file_engine, expire_on_commit=False) as setup:
        world = seed_world(setup, position=1, question_count=3)
        attempt_id = world.attempt.id
        setup.commit()

    outcomes = _run_two_navigations(file_engine, attempt_id, clock)

    successes = [o for o in outcomes if o[0] == "ok"]
    failures = [o for o in outcomes if o[0] == "error"]

    assert len(successes) == 1, f"exactly one request should advance: {outcomes}"
    assert len(failures) == 1, f"exactly one request should be refused: {outcomes}"
    assert isinstance(failures[0][1], ConcurrentNavigationError), (
        f"the losing request must raise ConcurrentNavigationError, got {failures[0][1]!r}"
    )

    with Session(file_engine, expire_on_commit=False) as check:
        # One step, not two: the losing request must not have advanced the row.
        assert persisted_position(check, attempt_id) == 2


def test_a_concurrent_request_cannot_skip_a_question(file_engine, clock):
    """The losing request leaves the position one step forward, never two.

    Same race as above, asserted from the other direction: if the second request
    had re-read the winner's committed position and advanced again, the persisted
    value would be 3 and the candidate would have skipped position 2 entirely.

    Scope of the evidence: this is a SQLite smoke test. It does not prove
    PostgreSQL ``FOR UPDATE`` lock blocking. SQLite treats ``FOR UPDATE`` as a
    no-op, so the two threads are not serialized by a row lock and this test
    cannot distinguish correct lock ordering from incorrect lock ordering. It
    asserts the observable outcome (a single step) but not the mechanism that
    produces it on PostgreSQL.

    The mechanism is covered by
    ``test_a_request_holding_a_stale_position_cannot_advance``.
    """

    with Session(file_engine, expire_on_commit=False) as setup:
        world = seed_world(setup, position=1, question_count=4)
        attempt_id = world.attempt.id
        setup.commit()

    outcomes = _run_two_navigations(file_engine, attempt_id, clock)

    assert sum(1 for o in outcomes if o[0] == "ok") == 1

    with Session(file_engine, expire_on_commit=False) as check:
        final = persisted_position(check, attempt_id)

    assert final == 2, f"position must advance by exactly one, got {final}"


def test_the_captured_position_is_taken_before_the_locks(file_engine, clock):
    """The CAS predicate comes from an unlocked read that precedes the locks.

    This pins the ordering that makes the guard real. If the position were read
    after the invitation and attempt locks, a competing request would re-read the
    winner's committed value and advance again. The assertion is on the sequence of
    operations, because that sequence is the guarantee.
    """

    with Session(file_engine, expire_on_commit=False) as setup:
        world = seed_world(setup, position=1, question_count=3)
        attempt_id = world.attempt.id
        setup.commit()

    order = []

    original_capture = navigation_service._capture_position
    original_resolve = navigation_service._resolve_attempt

    def tracking_capture(db, attempt_id_arg):
        order.append("capture")
        return original_capture(db, attempt_id_arg)

    def tracking_resolve(db, token, now_fn):
        order.append("locked_resolve")
        return original_resolve(db, token, now_fn)

    navigation_service._capture_position = tracking_capture
    navigation_service._resolve_attempt = tracking_resolve
    try:
        with Session(file_engine, expire_on_commit=False) as session:
            navigate_to_next_question(session, TOKEN, now_fn=clock)
            session.commit()
    finally:
        navigation_service._capture_position = original_capture
        navigation_service._resolve_attempt = original_resolve

    assert order == ["capture", "locked_resolve"], (
        f"the position must be captured before the locked resolution, got {order}"
    )


def test_a_sequential_retry_still_advances_again(file_engine, clock):
    """A committed retry is a genuine second navigation, not a refused duplicate.

    The compare-and-swap resolves concurrency, not repetition. After the first
    request commits, a second request captures the new position and legitimately
    advances from it. Issue #130 does not require sequential idempotency, so this
    pins the actual behaviour rather than implying a guarantee that does not exist.
    """

    with Session(file_engine, expire_on_commit=False) as setup:
        world = seed_world(setup, position=1, question_count=3)
        attempt_id = world.attempt.id
        setup.commit()

    with Session(file_engine, expire_on_commit=False) as session:
        first = navigate_to_next_question(session, TOKEN, now_fn=clock)
        session.commit()
    with Session(file_engine, expire_on_commit=False) as session:
        second = navigate_to_next_question(session, TOKEN, now_fn=clock)
        session.commit()

    assert (first.position, second.position) == (2, 3)

def test_a_request_holding_a_stale_position_cannot_advance(file_engine, clock):
    """Deterministic model of the PostgreSQL interleaving the fix targets.

    SQLite cannot reproduce PostgreSQL's ``FOR UPDATE`` blocking, so a threaded
    race here proves nothing about row locks. This test instead reproduces the
    exact *sequence* those locks produce, deterministically:

    1. request A captures position 1;
    2. request B captures position 1 as well, then runs to completion and commits,
       leaving the attempt on position 2;
    3. request A now proceeds through its locked resolution and its conditional
       update, still holding the position it captured in step 1.

    Under the pre-fix flow, A would have read the position only after the locks, so
    it would have seen 2 and advanced to 3. Here A's predicate names 1, the row
    holds 2, the update matches nothing, and A is refused. That is the guarantee
    the compare-and-swap provides on PostgreSQL, asserted without pretending SQLite
    has PostgreSQL's locking.
    """

    with Session(file_engine, expire_on_commit=False) as setup:
        world = seed_world(setup, position=1, question_count=4)
        attempt_id = world.attempt.id
        setup.commit()

    captured = {}
    original_capture = navigation_service._capture_position
    release = {"done": False}

    def capture_then_let_the_other_win(db, attempt_id_arg):
        position = original_capture(db, attempt_id_arg)
        if not release["done"]:
            # First caller: record the stale position, let the winner commit, then
            # return the stale value so this request continues from it.
            captured["stale"] = position
            release["done"] = True
            with Session(file_engine, expire_on_commit=False) as winner:
                winner_result = navigate_to_next_question(
                    winner, TOKEN, now_fn=clock
                )
                winner.commit()
            captured["winner_position"] = winner_result.position
        return position

    navigation_service._capture_position = capture_then_let_the_other_win
    try:
        with Session(file_engine, expire_on_commit=False) as loser:
            with pytest.raises(ConcurrentNavigationError):
                navigate_to_next_question(loser, TOKEN, now_fn=clock)
            loser.rollback()
    finally:
        navigation_service._capture_position = original_capture

    assert captured["stale"] == 1
    assert captured["winner_position"] == 2

    with Session(file_engine, expire_on_commit=False) as check:
        # Exactly one step: the stale request wrote nothing.
        assert persisted_position(check, attempt_id) == 2
