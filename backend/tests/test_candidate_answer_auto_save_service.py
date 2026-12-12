"""Issue #128 tests: the candidate answer auto-save service.

Isolation
---------
``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it, and no PostgreSQL server is contacted.

The suite runs on in-memory SQLite created from the real ORM metadata. That
proves the persistence rules, the eligibility gates, the option-membership check,
and the current-question resolution. It does **not** prove PostgreSQL row locking
or real concurrent serialization: ``FOR UPDATE`` is a no-op on SQLite, and a test
that claimed otherwise would be claiming something the dialect cannot support.
"""

import ast
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue128:issue128@127.0.0.1:1/issue128_test_unused"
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
from app.schemas.candidate_answer_submission import (  # noqa: E402
    CandidateAnswerSubmissionRequest,
    CandidateAnswerSubmissionResponse,
)
from app.services import candidate_answer_auto_save as service  # noqa: E402
from app.services.candidate_answer_auto_save import (  # noqa: E402
    AnswerNotWritableError,
    CurrentQuestionUnavailableError,
    InvalidCurrentPositionError,
    OptionNotInCurrentQuestionError,
    save_candidate_answer,
)
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)

BASE = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
TOKEN = "issue128-auto-save-token-value"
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

    Every constraint except the foreign keys is carried over unchanged. The
    foreign keys cannot be carried over: a ``ForeignKeyConstraint`` object is
    already bound to the original table's columns, and re-parenting it into a new
    ``Table`` is refused. The constraints this suite actually depends on are
    therefore declared explicitly in the fixture, with string targets resolved
    against the shared metadata, so the database-level guarantees being tested are
    genuinely enforced rather than assumed.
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

    # ``candidate_answers`` keeps the four foreign keys the model declares,
    # including the two composite ones this issue relies on: the pair
    # (attempt_id, exam_question_id) must exist in the attempt's own order, and
    # the pair (selected_option_id, exam_question_id) must exist in the option
    # table. Those are the database-level guarantees that make an unassigned
    # question and a cross-question option unrepresentable, so they are declared
    # here exactly as the model declares them.
    #
    # ``attempt_question_orders`` and ``exam_question_options`` keep their unique
    # constraints, which the composite foreign keys require as their parent key.
    #
    # ``attempt_events.event_metadata`` declares a PostgreSQL server default of
    # ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
    # duration of the create and restored in ``finally``, so the model metadata is
    # left exactly as declared.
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
            _table_from(AttemptQuestionOrder, metadata).create(connection)
            _table_from(
                CandidateAnswer, metadata, extra_constraints=answer_constraints
            ).create(connection)
            _table_from(AttemptEvent, metadata).create(connection)
    finally:
        metadata_column.server_default = original_default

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
    question_count=2,
    assigned_count=None,
    options_per_question=3,
    token=TOKEN,
    started_at=BASE,
    deadline_at=BASE + timedelta(minutes=20),
    expires_at=BASE + timedelta(days=1),
    exam_name="Issue 128 exam",
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    ``question_count`` questions are owned by the invitation. ``assigned_count``
    of them (default: all) are then placed in the attempt's persisted order, so
    a test can leave a snapshot question unassigned.
    """

    if assigned_count is None:
        assigned_count = question_count

    candidate = Candidate(first_name="Sara", last_name="Ahmadi", email="sara@example.test")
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

    for order_index in range(assigned_count):
        row = AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=world.questions[order_index].id,
            position=order_index + 1,
        )
        db.add(row)
        world.order.append(row)
    db.flush()

    return world


def add_foreign_exam_option(db, *, exam_name="Another exam"):
    """An option belonging to another invitation's snapshot question."""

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

    candidate_id = db.scalar(select(Candidate.id).order_by(Candidate.id))
    invitation = ExamInvitation(
        candidate_id=candidate_id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.ACCEPTED,
        created_at=BASE - timedelta(hours=2),
        expires_at=BASE + timedelta(days=1),
    )
    db.add(invitation)
    db.flush()

    question = ExamQuestion(
        exam_invitation_id=invitation.id,
        text="Foreign question",
        score=5,
    )
    db.add(question)
    db.flush()

    option = ExamQuestionOption(
        exam_invitation_id=invitation.id,
        exam_question_id=question.id,
        text="Foreign option",
        is_correct=True,
        position=1,
    )
    db.add(option)
    db.flush()
    return option


def store_answer(db, attempt, question, option=None, *, at=BASE):
    """Write an answer row directly, for arranging a starting state."""

    row = CandidateAnswer(
        attempt_id=attempt.id,
        exam_question_id=question.id,
        selected_option_id=None if option is None else option.id,
        submitted_at=at,
    )
    db.add(row)
    db.flush()
    return row


def stored_answers(db):
    """Every answer row, read from the table rather than the identity map."""

    return list(
        db.execute(
            select(
                CandidateAnswer.id,
                CandidateAnswer.attempt_id,
                CandidateAnswer.exam_question_id,
                CandidateAnswer.selected_option_id,
                CandidateAnswer.submitted_at,
            ).order_by(CandidateAnswer.id.asc())
        ).all()
    )


def save(db, clock, request, *, token=TOKEN):
    """Call the service with the test clock."""

    return save_candidate_answer(db, token, request, now_fn=clock)


def select_option(option):
    return CandidateAnswerSubmissionRequest(selected_option_id=option.id)


def clear_answer():
    return CandidateAnswerSubmissionRequest(clear=True)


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
    db.flush()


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
    db.flush()


# ---------------------------------------------------------------------------
# 1-5: creation, update, clearing, and no duplicates
# ---------------------------------------------------------------------------


def test_first_selection_creates_one_answer_row(db, clock):
    world = seed_world(db)
    option = world.option(0, 1)

    response = save(db, clock, select_option(option))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].attempt_id == world.attempt.id
    assert rows[0].exam_question_id == world.questions[0].id
    assert rows[0].selected_option_id == option.id
    assert response.selected_option_id == option.id


def test_a_later_selection_updates_the_same_row(db, clock):
    world = seed_world(db)
    first = world.option(0, 0)
    second = world.option(0, 2)

    save(db, clock, select_option(first))
    first_row_id = stored_answers(db)[0].id

    response = save(db, clock, select_option(second))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == first_row_id
    assert rows[0].selected_option_id == second.id
    assert response.selected_option_id == second.id


def test_explicit_clear_stores_null_and_keeps_the_row(db, clock):
    world = seed_world(db)
    option = world.option(0, 1)

    save(db, clock, select_option(option))
    row_id = stored_answers(db)[0].id

    response = save(db, clock, clear_answer())

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].selected_option_id is None
    assert response.selected_option_id is None


def test_reselection_after_a_clear_updates_the_retained_row(db, clock):
    world = seed_world(db)
    first = world.option(0, 0)
    second = world.option(0, 2)

    save(db, clock, select_option(first))
    row_id = stored_answers(db)[0].id
    save(db, clock, clear_answer())
    assert stored_answers(db)[0].id == row_id

    response = save(db, clock, select_option(second))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].selected_option_id == second.id
    assert response.selected_option_id == second.id


def test_repeated_saves_do_not_create_duplicate_rows(db, clock):
    world = seed_world(db)
    option = world.option(0, 1)

    for _ in range(5):
        save(db, clock, select_option(option))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].selected_option_id == option.id


def test_a_clear_is_not_a_missing_request(db, clock):
    """An explicit clear writes; an empty body is refused by the contract."""

    world = seed_world(db)

    with pytest.raises(ValueError):
        CandidateAnswerSubmissionRequest()

    response = save(db, clock, clear_answer())
    assert response.selected_option_id is None
    assert len(stored_answers(db)) == 1
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 6-10: question and option targeting
# ---------------------------------------------------------------------------


def test_an_option_from_another_question_is_rejected(db, clock):
    world = seed_world(db)
    other_question_option = world.option(1, 1)

    with pytest.raises(OptionNotInCurrentQuestionError):
        save(db, clock, select_option(other_question_option))

    assert stored_answers(db) == []


def test_an_option_from_another_invitation_is_rejected(db, clock):
    world = seed_world(db)
    foreign = add_foreign_exam_option(db)

    with pytest.raises(OptionNotInCurrentQuestionError):
        save(db, clock, select_option(foreign))

    assert stored_answers(db) == []


def test_an_unassigned_question_cannot_be_targeted(db, clock):
    """A selected question with no order row is unreachable.

    The request carries no question identifier at all, so the only question this
    service can write to is the one the attempt's own order names at the attempt's
    own position. An option of the unassigned question is therefore refused, and
    the saved row lands on the assigned question.
    """

    world = seed_world(db, question_count=3, assigned_count=2)
    unassigned_option = world.option(2, 1)

    with pytest.raises(OptionNotInCurrentQuestionError):
        save(db, clock, select_option(unassigned_option))

    assert stored_answers(db) == []

    response = save(db, clock, select_option(world.option(0, 1)))
    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].exam_question_id == world.questions[0].id
    assert response.selected_option_id == world.option(0, 1).id


def test_a_non_current_question_cannot_be_targeted(db, clock):
    """An assigned question that is not the current one is refused."""

    world = seed_world(db, position=1)
    later_question_option = world.option(1, 1)

    with pytest.raises(OptionNotInCurrentQuestionError):
        save(db, clock, select_option(later_question_option))

    assert stored_answers(db) == []


def test_the_answer_targets_the_persisted_current_question(db, clock):
    """Moving the persisted position moves the target, and nothing else does."""

    world = seed_world(db, position=2)

    response = save(db, clock, select_option(world.option(1, 1)))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].exam_question_id == world.questions[1].id
    assert response.selected_option_id == world.option(1, 1).id


def test_a_missing_current_position_is_rejected(db, clock):
    world = seed_world(db, position=None)

    with pytest.raises(InvalidCurrentPositionError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


def test_a_position_with_no_order_row_is_rejected(db, clock):
    """A running attempt whose position does not resolve fails closed."""

    world = seed_world(db, question_count=2, assigned_count=2, position=2)
    world.order[1].position = 9
    db.flush()

    with pytest.raises(CurrentQuestionUnavailableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


# ---------------------------------------------------------------------------
# 11: attempt status eligibility
# ---------------------------------------------------------------------------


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
def test_a_non_running_attempt_is_rejected(db, clock, status):
    world = seed_world(db, status=status)

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


def test_a_terminal_attempt_does_not_change_an_existing_answer(db, clock):
    """FR-22: after a terminal status, changing an answer is not possible."""

    world = seed_world(db)
    original = world.option(0, 1)
    save(db, clock, select_option(original))

    world.attempt.status = AttemptStatus.SUBMITTED
    db.flush()

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 2)))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].selected_option_id == original.id


def test_a_terminal_attempt_rejects_a_clear(db, clock):
    world = seed_world(db)
    original = world.option(0, 1)
    save(db, clock, select_option(original))

    world.attempt.status = AttemptStatus.TIMED_OUT
    db.flush()

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, clear_answer())

    assert stored_answers(db)[0].selected_option_id == original.id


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
def test_the_status_gate_refuses_on_its_own(db, status):
    """The status gate is independent of the invitation validation gate.

    Through the token path an ineligible status is already refused by the
    validation outcome, so the two gates overlap there and a test that only goes
    through ``save_candidate_answer`` cannot tell them apart. This exercises the
    gate directly, which is what makes it defence in depth rather than dead code:
    it refuses the attempt even when the validation step is bypassed, which is the
    situation a status change committed between validation and the lock would
    produce.
    """

    world = seed_world(db, status=status)

    with pytest.raises(AnswerNotWritableError):
        service._assert_answer_writable(db, world.attempt)


def test_the_status_gate_admits_a_running_attempt(db):
    """The gate is a gate, not a blanket refusal."""

    world = seed_world(db, status=AttemptStatus.IN_PROGRESS)

    service._assert_answer_writable(db, world.attempt)


# ---------------------------------------------------------------------------
# 12-16: active interruption, recovery, and answer preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_open_interruption_rejects_writes(db, clock, source):
    """FR-23: while a recording source is down, new answers are not accepted.

    The attempt stays ``In Progress`` here, which is why a status check alone
    would not catch this.
    """

    world = seed_world(db)
    add_outage(db, world.attempt, source, started_at=BASE)
    clock.advance(5)

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_open_interruption_rejects_a_clear(db, clock, source):
    world = seed_world(db)
    original = world.option(0, 1)
    save(db, clock, select_option(original))

    add_outage(db, world.attempt, source, started_at=BASE)
    clock.advance(5)

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, clear_answer())

    assert stored_answers(db)[0].selected_option_id == original.id


def test_an_open_internet_outage_does_not_reject_a_write(db, clock):
    """Issue #313: connectivity is not a timer pause, so it does not block a write.

    A request that reached the backend proves the client is connected again, so a
    still-open historical ``NetworkDisconnected`` event must not refuse the write.
    """

    world = seed_world(db)
    add_outage(db, world.attempt, "internet", started_at=BASE)
    clock.advance(5)

    response = save(db, clock, select_option(world.option(0, 2)))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].selected_option_id == world.option(0, 2).id
    assert response.selected_option_id == world.option(0, 2).id


def test_an_open_internet_outage_does_not_reject_a_clear(db, clock):
    """A connectivity event does not block clearing an answer either."""

    world = seed_world(db)
    save(db, clock, select_option(world.option(0, 1)))

    add_outage(db, world.attempt, "internet", started_at=BASE)
    clock.advance(5)

    save(db, clock, clear_answer())

    assert stored_answers(db)[0].selected_option_id is None


def test_a_saved_answer_survives_an_interruption_and_recovery(db, clock):
    """FR-19 and NFR-04: an outage never clears a saved answer."""

    world = seed_world(db)
    original = world.option(0, 1)
    save(db, clock, select_option(original))
    row_id = stored_answers(db)[0].id

    add_outage(db, world.attempt, "webcam", started_at=BASE)
    clock.advance(30)

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 2)))

    close_outage(db, world.attempt, "webcam", ended_at=clock.now)
    clock.advance(1)

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].selected_option_id == original.id


def test_an_attempt_accepts_answers_again_after_recovery(db, clock):
    world = seed_world(db)
    add_outage(db, world.attempt, "screen", started_at=BASE)
    clock.advance(20)
    close_outage(db, world.attempt, "screen", ended_at=clock.now)
    clock.advance(1)

    response = save(db, clock, select_option(world.option(0, 2)))

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].selected_option_id == world.option(0, 2).id
    assert response.selected_option_id == world.option(0, 2).id


def test_one_recovered_source_still_blocks_while_another_is_open(db, clock):
    """Recovery is per source: every recording source must be back."""

    world = seed_world(db)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    add_outage(db, world.attempt, "screen", started_at=BASE)
    clock.advance(10)

    close_outage(db, world.attempt, "webcam", ended_at=clock.now)
    clock.advance(1)

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


def test_an_over_budget_interruption_is_refused_by_status(db, clock):
    """Past the budget the attempt is ``Interrupted``, which is a terminal gate."""

    world = seed_world(db)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    clock.advance(121)

    world.attempt.status = AttemptStatus.INTERRUPTED
    db.flush()

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


def test_a_closed_interval_from_the_past_does_not_block(db, clock):
    """A recovered outage is history; it must not gate a later write."""

    world = seed_world(db)
    add_outage(db, world.attempt, "webcam", started_at=BASE)
    close_outage(db, world.attempt, "webcam", ended_at=BASE + timedelta(seconds=5))
    clock.advance(10)

    response = save(db, clock, select_option(world.option(0, 1)))

    assert response.selected_option_id == world.option(0, 1).id


# ---------------------------------------------------------------------------
# 17: the position is never advanced
# ---------------------------------------------------------------------------


def test_the_service_never_advances_the_question_position(db, clock):
    world = seed_world(db, position=1)

    save(db, clock, select_option(world.option(0, 1)))
    save(db, clock, select_option(world.option(0, 2)))
    save(db, clock, clear_answer())

    db.refresh(world.attempt)
    assert world.attempt.current_question_position == 1


def test_saving_does_not_create_or_reorder_order_rows(db, clock):
    world = seed_world(db, position=1)
    before = [(row.position, row.exam_question_id) for row in world.order]

    save(db, clock, select_option(world.option(0, 1)))

    after = [
        (row.position, row.exam_question_id)
        for row in db.scalars(
            select(AttemptQuestionOrder)
            .where(AttemptQuestionOrder.attempt_id == world.attempt.id)
            .order_by(AttemptQuestionOrder.position.asc())
        ).all()
    ]
    assert after == before


# ---------------------------------------------------------------------------
# 18: submitted_at
# ---------------------------------------------------------------------------


def test_every_accepted_write_refreshes_submitted_at(db, clock):
    world = seed_world(db)

    save(db, clock, select_option(world.option(0, 1)))
    first = stored_answers(db)[0].submitted_at

    clock.advance(7)
    save(db, clock, select_option(world.option(0, 2)))
    second = stored_answers(db)[0].submitted_at

    clock.advance(11)
    save(db, clock, clear_answer())
    third = stored_answers(db)[0].submitted_at

    assert first != second
    assert second != third
    assert len(stored_answers(db)) == 1


def test_the_returned_timestamp_is_the_server_clock_and_timezone_aware(db, clock):
    world = seed_world(db)

    response = save(db, clock, select_option(world.option(0, 1)))

    assert isinstance(response, CandidateAnswerSubmissionResponse)
    assert response.submitted_at.tzinfo is not None
    assert response.submitted_at.utcoffset() is not None
    assert response.submitted_at == clock.now


def test_a_clear_also_carries_a_timezone_aware_timestamp(db, clock):
    world = seed_world(db)

    response = save(db, clock, clear_answer())

    assert response.selected_option_id is None
    assert response.submitted_at.tzinfo is not None
    assert response.submitted_at == clock.now


# ---------------------------------------------------------------------------
# 19: caller-owned transaction
# ---------------------------------------------------------------------------


def test_the_service_never_commits_rolls_back_or_begins(db, clock):
    """The caller owns the transaction; the service only flushes.

    Checked on the module's own source so the guarantee does not depend on which
    branch a particular test happens to execute.
    """

    tree = ast.parse(open(SERVICE_SOURCE, encoding="utf-8").read())

    forbidden = {"commit", "rollback", "begin"}
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in forbidden:
                found.add(node.func.attr)

    assert found == set()


def test_the_service_flushes_but_leaves_the_transaction_open(db, clock):
    world = seed_world(db)

    save(db, clock, select_option(world.option(0, 1)))

    assert db.in_transaction()
    db.rollback()

    assert stored_answers(db) == []


def test_the_service_does_not_commit_the_callers_pending_work(db, clock):
    """A caller's uncommitted row must survive the service call."""

    world = seed_world(db)
    pending = CandidateAnswer(
        attempt_id=world.attempt.id,
        exam_question_id=world.questions[1].id,
        selected_option_id=world.option(1, 1).id,
        submitted_at=BASE,
    )
    db.add(pending)

    save(db, clock, select_option(world.option(0, 1)))

    assert db.in_transaction()
    db.rollback()
    assert stored_answers(db) == []


# ---------------------------------------------------------------------------
# 20: logging and privacy
# ---------------------------------------------------------------------------


def test_the_service_logs_no_token_answer_or_content(db, clock, caplog):
    world = seed_world(db)
    option = world.option(0, 1)

    with caplog.at_level(logging.DEBUG):
        save(db, clock, select_option(option))

    text = "\n".join(record.getMessage() for record in caplog.records)

    assert TOKEN not in text
    assert str(option.id) not in text
    assert option.text not in text
    assert world.questions[0].text not in text
    assert "correct" not in text.lower()
    assert "score" not in text.lower()


def test_the_service_logs_the_attempt_and_the_operation_shape(db, clock, caplog):
    world = seed_world(db)

    with caplog.at_level(logging.INFO):
        save(db, clock, select_option(world.option(0, 1)))

    messages = [record.getMessage() for record in caplog.records]
    assert any(
        f"attempt_id={world.attempt.id}" in message for message in messages
    )
    assert any("cleared=False" in message for message in messages)


def test_a_rejected_write_logs_nothing_about_the_selection(db, clock, caplog):
    world = seed_world(db, status=AttemptStatus.SUBMITTED)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(AnswerNotWritableError):
            save(db, clock, select_option(world.option(0, 1)))

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert TOKEN not in text
    assert world.option(0, 1).text not in text


# ---------------------------------------------------------------------------
# Invitation resolution
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token",
    ["", "   ", "not-the-right-token", None, 12345],
)
def test_an_unusable_token_is_refused_generically(db, clock, token):
    seed_world(db)

    with pytest.raises(AnswerNotWritableError):
        save_candidate_answer(
            db,
            token,
            CandidateAnswerSubmissionRequest(selected_option_id=1),
            now_fn=clock,
        )

    assert stored_answers(db) == []


def test_a_token_binds_the_write_to_its_own_attempt(db, clock):
    """Two invitations, two attempts: the token decides which one is written."""

    first = seed_world(db)
    second = seed_world(db, token="a-different-token", exam_name="Second exam")

    response = save(
        db,
        clock,
        select_option(second.option(0, 1)),
        token="a-different-token",
    )

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].attempt_id == second.attempt.id
    assert rows[0].attempt_id != first.attempt.id
    assert rows[0].exam_question_id == second.questions[0].id
    assert response.selected_option_id == second.option(0, 1).id


def test_one_invitation_cannot_write_to_another_attempts_question(db, clock):
    """An option of a different attempt's question is refused, not redirected."""

    first = seed_world(db)
    seed_world(db, token="a-different-token", exam_name="Second exam")

    with pytest.raises(OptionNotInCurrentQuestionError):
        save(
            db,
            clock,
            select_option(first.option(0, 1)),
            token="a-different-token",
        )

    assert stored_answers(db) == []


def test_an_expired_invitation_window_does_not_stop_a_running_attempt(db, clock):
    """FR-10: an attempt started inside the window runs to its own deadline."""

    world = seed_world(db, expires_at=BASE - timedelta(days=1))

    response = save(db, clock, select_option(world.option(0, 1)))

    assert response.selected_option_id == world.option(0, 1).id


def test_an_attempt_past_its_own_deadline_is_refused(db, clock):
    world = seed_world(db, deadline_at=BASE - timedelta(minutes=1))

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


def test_a_cancelled_exam_is_refused(db, clock):
    world = seed_world(db)
    world.exam.status = ExamStatus.CANCELLED
    db.flush()

    with pytest.raises(AnswerNotWritableError):
        save(db, clock, select_option(world.option(0, 1)))

    assert stored_answers(db) == []


# ---------------------------------------------------------------------------
# Database-level guarantees this service relies on
# ---------------------------------------------------------------------------


def test_the_database_refuses_a_duplicate_answer_row(db, clock):
    """``uq_candidate_answers_attempt_question`` is the last line of defence."""

    from sqlalchemy.exc import IntegrityError

    world = seed_world(db)
    option = world.option(0, 1)
    store_answer(db, world.attempt, world.questions[0], option)

    db.add(
        CandidateAnswer(
            attempt_id=world.attempt.id,
            exam_question_id=world.questions[0].id,
            selected_option_id=world.option(0, 2).id,
            submitted_at=BASE,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_the_database_refuses_an_answer_for_an_unassigned_question(db, clock):
    """The composite foreign key refuses a question outside the attempt's order."""

    from sqlalchemy.exc import IntegrityError

    world = seed_world(db, question_count=3, assigned_count=2)

    db.add(
        CandidateAnswer(
            attempt_id=world.attempt.id,
            exam_question_id=world.questions[2].id,
            selected_option_id=world.option(2, 1).id,
            submitted_at=BASE,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_the_database_refuses_a_cross_question_option(db, clock):
    """The composite foreign key refuses an option of another question."""

    from sqlalchemy.exc import IntegrityError

    world = seed_world(db)

    db.add(
        CandidateAnswer(
            attempt_id=world.attempt.id,
            exam_question_id=world.questions[0].id,
            selected_option_id=world.option(1, 1).id,
            submitted_at=BASE,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_a_cleared_row_is_permitted_by_the_composite_foreign_key(db, clock):
    """A NULL selection alongside a real question is representable."""

    world = seed_world(db)

    response = save(db, clock, clear_answer())

    assert response.selected_option_id is None
    assert len(stored_answers(db)) == 1


# ---------------------------------------------------------------------------
# Isolation guards
# ---------------------------------------------------------------------------


def test_the_suite_never_touches_the_configured_database(db, engine):
    """The session is bound to the in-memory SQLite engine, not the configured one."""

    assert engine.url.get_backend_name() == "sqlite"
    assert str(engine.url.database) == ":memory:"
    assert db.get_bind() is engine


def test_the_service_imports_no_database_construction(db):
    """No engine, session factory, or connection is built by the service."""

    tree = ast.parse(open(SERVICE_SOURCE, encoding="utf-8").read())

    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)

    assert "app.database.session" not in imported
    assert "app.core.config" not in imported
    assert "create_engine" not in imported


def test_the_service_never_references_the_reusable_question_bank(db):
    """Only the exam snapshot is read; the bank is never imported."""

    tree = ast.parse(open(SERVICE_SOURCE, encoding="utf-8").read())

    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Name):
            names.add(node.id)

    assert "Question" not in names
    assert "QuestionOption" not in names
