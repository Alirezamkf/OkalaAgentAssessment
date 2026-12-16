"""Issue #133 tests: the candidate final-assessment-submission service.

Isolation
---------
``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it, and no PostgreSQL server is contacted.

The suite runs on in-memory SQLite created from the real ORM metadata. That
proves the persistence rules, the eligibility gates, the unanswered-count rule,
the idempotent repeat, and the privacy of what is logged. It does **not** prove
PostgreSQL row locking or real concurrent serialization: ``FOR UPDATE`` is a no-op
on SQLite, and a test that claimed otherwise would be claiming something the
dialect cannot support. That is what the companion PostgreSQL suite is for.
"""

import ast
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue133:issue133@127.0.0.1:1/issue133_test_unused"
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
from app.models.attempt_event import AttemptEvent  # noqa: E402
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
from app.services import candidate_assessment_submission as service  # noqa: E402
from app.services.candidate_assessment_submission import (  # noqa: E402
    AttemptExpiredError,
    InconsistentSubmissionStateError,
    SubmissionNotAllowedError,
    submit_candidate_assessment,
)
from app.services.invitation_token import hash_invitation_token  # noqa: E402
from app.services.recording_finalization import (  # noqa: E402
    InconsistentRecordingFinalizationStateError,
    finalize_attempt_recordings,
)
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services.recording_interruption import (  # noqa: E402
    InterruptionOutcome,
    InterruptionSource,
    report_source_recovered,
    report_source_unavailable,
)

BASE = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
TOKEN = "issue133-submission-token-value"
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
    ``Table`` is refused. The composite keys this suite depends on are therefore
    declared explicitly in the fixture, with string targets resolved against the
    shared metadata, so the database-level guarantees being tested are genuinely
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

    # ``candidate_answers`` keeps the two composite foreign keys this issue's
    # counting rule depends on: (attempt_id, exam_question_id) must exist in the
    # attempt's own order, and (selected_option_id, exam_question_id) must exist
    # in the option table. Those are what make an answer for an unassigned
    # question unrepresentable, so they are declared exactly as the model does.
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
        # them, and neither is read by the service under test.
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
        exam_name = f"Issue 133 exam {suffix}"
    if candidate_email is None:
        candidate_email = f"sara133-{suffix}@example.test"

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
                exam_question_id=question.id,
                exam_invitation_id=invitation.id,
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
    db.flush()
    return row


def submit(db, clock, token=TOKEN):
    return submit_candidate_assessment(db, token, now_fn=clock)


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


def stored_order(db, attempt_id):
    return (
        db.execute(
            select(AttemptQuestionOrder)
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        )
        .scalars()
        .all()
    )


# ---------------------------------------------------------------------------
# 1. Successful submission with every question answered
# ---------------------------------------------------------------------------


def test_every_question_answered_submits_with_zero_unanswered(db, clock):
    world = seed_world(db)
    for index in range(3):
        answer(db, world, index)

    response = submit(db, clock)

    assert response.status is AttemptStatus.SUBMITTED
    assert response.unanswered_question_count == 0
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


def test_a_fully_answered_submission_stamps_the_server_instant(db, clock):
    world = seed_world(db)
    for index in range(3):
        answer(db, world, index)

    response = submit(db, clock)

    assert response.submitted_at == BASE
    assert stored_completed_at(db, world.attempt.id) == BASE


# ---------------------------------------------------------------------------
# 2. Submission with some unanswered questions
# ---------------------------------------------------------------------------


def test_some_unanswered_questions_are_counted_and_do_not_block(db, clock):
    world = seed_world(db)
    answer(db, world, 0)

    response = submit(db, clock)

    assert response.status is AttemptStatus.SUBMITTED
    assert response.unanswered_question_count == 2
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


def test_no_answers_at_all_counts_every_snapshot_question(db, clock):
    world = seed_world(db)

    response = submit(db, clock)

    assert response.unanswered_question_count == 3
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


# ---------------------------------------------------------------------------
# 3. Submission from an early question counts all remaining questions
# ---------------------------------------------------------------------------


def test_submitting_from_the_first_question_counts_all_remaining(db, clock):
    """FR-22: submission is possible from any question, not only the last."""

    world = seed_world(db, position=1, question_count=5)
    answer(db, world, 0)

    response = submit(db, clock)

    assert world.attempt.current_question_position == 1
    assert response.unanswered_question_count == 4


def test_the_count_ignores_the_current_position(db, clock):
    """A question never presented still counts; the position is not a filter."""

    early = seed_world(
        db, position=1, question_count=4, token="issue133-early-token"
    )
    answer(db, early, 0)
    first = submit(db, clock, token="issue133-early-token")
    assert first.unanswered_question_count == 3

    late = seed_world(db, position=4, question_count=4, token="issue133-late-token")
    answer(db, late, 0)
    second = submit(db, clock, token="issue133-late-token")
    assert second.unanswered_question_count == 3


def test_the_position_is_not_advanced_by_submission(db, clock):
    world = seed_world(db, position=2)

    submit(db, clock)

    assert world.attempt.current_question_position == 2


# ---------------------------------------------------------------------------
# 4. Questions with no answer row
# ---------------------------------------------------------------------------


def test_a_question_with_no_answer_row_is_unanswered(db, clock):
    world = seed_world(db, question_count=2)
    answer(db, world, 0)

    response = submit(db, clock)

    assert response.unanswered_question_count == 1
    assert len(stored_answers(db, world.attempt.id)) == 1


# ---------------------------------------------------------------------------
# 5. Cleared answers with selected_option_id NULL
# ---------------------------------------------------------------------------


def test_a_cleared_answer_counts_as_unanswered(db, clock):
    """Issue #128 keeps the row on a clear, so NULL must count as unanswered."""

    world = seed_world(db, question_count=2)
    answer(db, world, 0)
    answer(db, world, 1, cleared=True)

    response = submit(db, clock)

    assert response.unanswered_question_count == 1


def test_every_cleared_answer_counts_as_unanswered(db, clock):
    world = seed_world(db, question_count=3)
    for index in range(3):
        answer(db, world, index, cleared=True)

    response = submit(db, clock)

    assert response.unanswered_question_count == 3


def test_a_cleared_row_is_preserved_rather_than_deleted(db, clock):
    world = seed_world(db, question_count=2)
    answer(db, world, 0)
    cleared = answer(db, world, 1, cleared=True)

    submit(db, clock)

    rows = stored_answers(db, world.attempt.id)
    assert len(rows) == 2
    preserved = [row for row in rows if row.id == cleared.id]
    assert len(preserved) == 1
    assert preserved[0].selected_option_id is None


@pytest.mark.parametrize("foreign_reference", ["question", "option"])
def test_submission_rejects_answer_references_outside_its_snapshot(
    db,
    clock,
    foreign_reference,
):
    world = seed_world(db, question_count=2, token="current-invitation-token")
    other_world = seed_world(
        db,
        question_count=1,
        token="other-invitation-token",
        candidate_email="other-candidate@example.test",
    )
    question = world.questions[0]
    if foreign_reference == "question":
        question_id = other_world.questions[0].id
        option_id = other_world.option(0, 0).id
    else:
        question_id = question.id
        option_id = world.option(1, 0).id

    db.commit()
    connection = db.connection()
    connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
    connection.execute(
        CandidateAnswer.__table__.insert().values(
            attempt_id=world.attempt.id,
            exam_question_id=question_id,
            selected_option_id=option_id,
            submitted_at=BASE,
        )
    )
    db.commit()
    db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")

    with pytest.raises(InconsistentSubmissionStateError):
        submit(db, clock, token="current-invitation-token")


# ---------------------------------------------------------------------------
# 6. Every existing CandidateAnswer is preserved with its values
# ---------------------------------------------------------------------------


def test_every_answer_row_and_value_survives_submission(db, clock):
    world = seed_world(db, question_count=3)
    first = answer(db, world, 0, option_index=1)
    second = answer(db, world, 1, option_index=2)
    third = answer(db, world, 2, cleared=True)

    expected = {
        first.id: first.selected_option_id,
        second.id: second.selected_option_id,
        third.id: None,
    }

    submit(db, clock)

    rows = stored_answers(db, world.attempt.id)
    assert {row.id: row.selected_option_id for row in rows} == expected


def test_submission_does_not_touch_the_answer_timestamp(db, clock):
    """The answer's own server instant is Issue #128's fact, not this one's."""

    world = seed_world(db, question_count=2)
    answer(db, world, 0)
    answer(db, world, 1)
    before = [row.submitted_at for row in stored_answers(db, world.attempt.id)]

    clock.advance(600)
    submit(db, clock)

    after = [row.submitted_at for row in stored_answers(db, world.attempt.id)]
    assert after == before


# ---------------------------------------------------------------------------
# 7. AttemptQuestionOrder rows and positions are preserved
# ---------------------------------------------------------------------------


def test_the_question_order_snapshot_is_unchanged(db, clock):
    world = seed_world(db, question_count=3)
    before = [
        (row.id, row.exam_question_id, row.position)
        for row in stored_order(db, world.attempt.id)
    ]

    submit(db, clock)

    after = [
        (row.id, row.exam_question_id, row.position)
        for row in stored_order(db, world.attempt.id)
    ]
    assert after == before


def test_submission_creates_no_question_order_row(db, clock):
    world = seed_world(db, question_count=2)

    submit(db, clock)

    assert len(stored_order(db, world.attempt.id)) == 2


# ---------------------------------------------------------------------------
# 8. Server-generated timezone-aware completed_at
# ---------------------------------------------------------------------------


def test_the_completion_instant_comes_from_the_injected_clock(db, clock):
    world = seed_world(db)
    clock.advance(90)

    response = submit(db, clock)

    assert response.submitted_at == BASE + timedelta(seconds=90)
    assert stored_completed_at(db, world.attempt.id) == BASE + timedelta(seconds=90)


def test_the_completion_instant_is_timezone_aware(db, clock):
    world = seed_world(db)

    response = submit(db, clock)

    assert response.submitted_at.tzinfo is not None
    assert response.submitted_at.utcoffset() is not None
    assert response.submitted_at.utcoffset() == timedelta(0)


def test_a_naive_clock_value_is_still_reported_as_aware(db, clock):
    """SQLite drops tzinfo on read; the response contract refuses a naive value."""

    world = seed_world(db)
    clock.now = datetime(2026, 12, 8, 9, 0)

    response = submit(db, clock)

    assert response.submitted_at.tzinfo is not None
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


# ---------------------------------------------------------------------------
# 9. Repeated submission preserves the original timestamp
# ---------------------------------------------------------------------------


def test_a_repeated_submission_keeps_the_original_instant(db, clock):
    world = seed_world(db)
    answer(db, world, 0)

    first = submit(db, clock)
    clock.advance(3600)
    second = submit(db, clock)

    assert second.submitted_at == first.submitted_at
    assert stored_completed_at(db, world.attempt.id) == first.submitted_at


def test_a_repeated_submission_writes_nothing(db, clock):
    world = seed_world(db)
    answer(db, world, 0)
    submit(db, clock)

    answers_before = [
        (row.id, row.selected_option_id)
        for row in stored_answers(db, world.attempt.id)
    ]
    order_before = [
        (row.id, row.position) for row in stored_order(db, world.attempt.id)
    ]

    clock.advance(60)
    submit(db, clock)

    assert [
        (row.id, row.selected_option_id)
        for row in stored_answers(db, world.attempt.id)
    ] == answers_before
    assert [
        (row.id, row.position) for row in stored_order(db, world.attempt.id)
    ] == order_before
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


def test_a_repeated_submission_reports_the_same_unanswered_count(db, clock):
    world = seed_world(db)
    answer(db, world, 0)

    first = submit(db, clock)
    second = submit(db, clock)

    assert second.unanswered_question_count == first.unanswered_question_count == 2


def test_a_submitted_attempt_without_a_completion_instant_is_refused(db, clock):
    world = seed_world(db, status=AttemptStatus.SUBMITTED, completed_at=None)

    with pytest.raises(InconsistentSubmissionStateError):
        submit(db, clock)


# ---------------------------------------------------------------------------
# 10. Invalid invitation tokens are rejected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["", "   ", "not-the-token", "a" * 500])
def test_an_invalid_token_is_refused(db, clock, token):
    seed_world(db)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock, token=token)


def test_an_invalid_token_leaves_the_attempt_untouched(db, clock):
    world = seed_world(db)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock, token="wrong")

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_invitation_without_an_attempt_is_refused(db, clock):
    """An accepted invitation that was never started has nothing to submit."""

    seed_world(db, create_attempt=False)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock)


# ---------------------------------------------------------------------------
# 11. Not Started attempts are rejected
# ---------------------------------------------------------------------------


def test_a_not_started_attempt_is_refused(db, clock):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.NOT_STARTED
    assert stored_completed_at(db, world.attempt.id) is None


# ---------------------------------------------------------------------------
# 12. Timed Out, Interrupted, and Cancelled are rejected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED],
)
def test_another_terminal_status_is_not_reported_as_a_submission(db, clock, status):
    world = seed_world(db, status=status)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock)

    assert stored_status(db, world.attempt.id) is status


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED],
)
def test_another_terminal_status_keeps_its_own_completion_instant(db, clock, status):
    original = BASE - timedelta(minutes=5)
    world = seed_world(db, status=status, completed_at=original)

    with pytest.raises(SubmissionNotAllowedError):
        submit(db, clock)

    assert stored_completed_at(db, world.attempt.id) == original


def test_an_expired_in_progress_attempt_is_refused_not_timed_out(db, clock):
    """Timeout processing belongs to its own issue; submission must not write it."""

    world = seed_world(
        db,
        status=AttemptStatus.IN_PROGRESS,
        deadline_at=BASE - timedelta(minutes=1),
    )

    with pytest.raises(AttemptExpiredError):
        submit(db, clock)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


# ---------------------------------------------------------------------------
# 13. An inconsistent invitation/attempt association is refused
# ---------------------------------------------------------------------------


def test_an_attempt_from_another_invitation_is_refused(db, clock):
    first = seed_world(db, candidate_email="one@x.test", exam_name="Exam one")
    second = seed_world(db, candidate_email="two@x.test", exam_name="Exam two")

    with pytest.raises(InconsistentSubmissionStateError):
        service._assert_association(second.attempt, first.invitation)


def test_a_matching_association_is_accepted(db, clock):
    world = seed_world(db)

    service._assert_association(world.attempt, world.invitation)


def test_a_candidate_mismatch_is_refused(db, clock):
    first = seed_world(db, candidate_email="one@x.test", exam_name="Exam one")
    second = seed_world(db, candidate_email="two@x.test", exam_name="Exam two")

    # Same invitation id, different candidate: the guard must still refuse.
    second.attempt.exam_invitation_id = first.invitation.id
    with pytest.raises(InconsistentSubmissionStateError):
        service._assert_association(second.attempt, first.invitation)


# ---------------------------------------------------------------------------
# 14. Concurrency: what SQLite can and cannot prove
# ---------------------------------------------------------------------------


def test_the_service_requests_a_row_lock_on_the_attempt(db, clock):
    """The lock is what serializes competing submissions on PostgreSQL.

    SQLite ignores ``FOR UPDATE``, so this asserts the statement the service
    builds rather than the effect of running it. The PostgreSQL suite proves the
    effect.
    """

    source = open(SERVICE_SOURCE, encoding="utf-8").read()

    assert ".with_for_update()" in source
    assert "populate_existing=True" in source


def test_the_invitation_is_validated_under_a_lock(db, clock):
    source = open(SERVICE_SOURCE, encoding="utf-8").read()

    assert "for_update=True" in source


def test_two_sequential_submissions_converge_on_one_instant(db, clock):
    """The idempotent path is what makes a retry safe on any dialect."""

    world = seed_world(db)
    answer(db, world, 0)

    first = submit(db, clock)
    clock.advance(120)
    second = submit(db, clock)
    third = submit(db, clock)

    assert first.submitted_at == second.submitted_at == third.submitted_at
    assert stored_completed_at(db, world.attempt.id) == first.submitted_at


# ---------------------------------------------------------------------------
# 15. Caller-owned transaction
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


def test_the_service_flushes_but_leaves_the_transaction_open(engine, clock):
    """The service flushes; the caller's rollback is what discards the change.

    The seed is committed first so the rollback has something to prove: if the
    service had committed, the transition would survive the caller's rollback.
    """

    with Session(engine, expire_on_commit=False) as session:
        world = seed_world(session)
        attempt_id = world.attempt.id
        session.commit()

    with Session(engine, expire_on_commit=False) as session:
        submit_candidate_assessment(session, TOKEN, now_fn=clock)
        assert session.in_transaction()
        session.rollback()

    with Session(engine, expire_on_commit=False) as session:
        assert stored_status(session, attempt_id) is AttemptStatus.IN_PROGRESS
        assert stored_completed_at(session, attempt_id) is None


def test_the_service_does_not_commit_the_callers_pending_work(db, clock):
    """A caller's uncommitted row must survive the service call."""

    world = seed_world(db, question_count=2)
    pending = CandidateAnswer(
        attempt_id=world.attempt.id,
        exam_question_id=world.questions[1].id,
        selected_option_id=world.option(1, 1).id,
        submitted_at=BASE,
    )
    db.add(pending)

    submit(db, clock)

    assert pending in db
    assert pending.id is not None


# ---------------------------------------------------------------------------
# 16. Logging privacy
# ---------------------------------------------------------------------------


def test_the_service_logs_no_token_or_answer_content(db, clock, caplog):
    world = seed_world(db)
    option = world.option(0, 1)
    answer(db, world, 0, option_index=1)

    with caplog.at_level(logging.DEBUG):
        submit(db, clock)

    text = "\n".join(record.getMessage() for record in caplog.records)

    assert TOKEN not in text
    # The option id is not logged. ``unanswered=2`` legitimately contains "2", so
    # the check is against the labelled field rather than a bare digit.
    assert f"option_id={option.id}" not in text
    assert "option 2" not in text
    assert "Question 1" not in text
    assert "selected_option" not in text


def test_the_service_logs_no_score_or_key(db, clock, caplog):
    world = seed_world(db)
    answer(db, world, 0)

    with caplog.at_level(logging.DEBUG):
        submit(db, clock)

    text = "\n".join(record.getMessage() for record in caplog.records).lower()

    for forbidden in ("official_score", "max_score", "is_correct", "answer_key"):
        assert forbidden not in text


def test_the_service_logs_the_attempt_and_the_count(db, clock, caplog):
    world = seed_world(db)
    answer(db, world, 0)

    with caplog.at_level(logging.INFO):
        submit(db, clock)

    text = "\n".join(record.getMessage() for record in caplog.records)

    assert str(world.attempt.id) in text
    assert "unanswered=2" in text


# ---------------------------------------------------------------------------
# 17. The response contract is the Issue #132 one
# ---------------------------------------------------------------------------


def test_the_response_carries_only_the_approved_fields(db, clock):
    world = seed_world(db)

    response = submit(db, clock)

    assert set(response.model_dump()) == {
        "status",
        "submitted_at",
        "unanswered_question_count",
    }


def test_the_response_never_carries_a_score(db, clock):
    world = seed_world(db)

    response = submit(db, clock)

    dumped = response.model_dump()
    for forbidden in ("official_score", "max_score", "score"):
        assert forbidden not in dumped


def test_the_service_does_not_write_a_score(db, clock):
    world = seed_world(db)
    answer(db, world, 0)

    submit(db, clock)

    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == world.attempt.id
        )
    ).one()
    assert row.official_score is None
    assert row.max_score is None


# ---------------------------------------------------------------------------
# 18. Recording finalization shares the authoritative submission transaction
# ---------------------------------------------------------------------------


def add_recording(
    db, attempt_id, source, status, *, started_at=BASE, ended_at=None
):
    recording = RecordingMetadata(
        attempt_id=attempt_id,
        source=source,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
    )
    db.add(recording)
    db.flush()
    return recording


def test_submission_marks_recordings_without_stored_media_as_failed(db, clock):
    world = seed_world(db)
    webcam = add_recording(db, world.attempt.id, "webcam", RecordingStatus.RECORDING)
    screen = add_recording(db, world.attempt.id, "screen", RecordingStatus.RECORDING)

    response = submit(db, clock)

    assert response.status is AttemptStatus.SUBMITTED
    assert webcam.status is RecordingStatus.FAILED
    assert screen.status is RecordingStatus.FAILED
    assert webcam.ended_at == BASE
    assert screen.ended_at == BASE
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


@pytest.mark.parametrize(
    "other_status", [RecordingStatus.INTERRUPTED, RecordingStatus.FAILED]
)
def test_recording_sources_without_stored_media_fail_independently_without_changing_attempt_status(
    db, clock, other_status
):
    world = seed_world(db)
    webcam = add_recording(db, world.attempt.id, "webcam", RecordingStatus.RECORDING)
    screen = add_recording(db, world.attempt.id, "screen", other_status)

    finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)

    assert webcam.status is RecordingStatus.FAILED
    assert webcam.ended_at == BASE
    assert screen.status is RecordingStatus.FAILED
    assert screen.ended_at == (BASE if other_status is RecordingStatus.INTERRUPTED else None)
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


def test_recovered_recording_gap_without_stored_media_is_not_completed(db, clock, monkeypatch):
    world = seed_world(db)
    webcam = add_recording(db, world.attempt.id, "webcam", RecordingStatus.RECORDING)
    monkeypatch.setattr(interruption_service, "_utc_now", clock)

    interruption = report_source_unavailable(
        db, world.attempt.id, InterruptionSource.WEBCAM
    )
    assert interruption.outcome is InterruptionOutcome.INTERRUPTED
    assert webcam.status is RecordingStatus.INTERRUPTED

    clock.advance(15)
    recovery = report_source_recovered(
        db, world.attempt.id, InterruptionSource.WEBCAM
    )
    assert recovery.outcome is InterruptionOutcome.RECOVERED
    assert webcam.status is RecordingStatus.RECORDING
    assert recovery.state.attempt_status is AttemptStatus.IN_PROGRESS

    finalization_instant = clock()
    finalize_attempt_recordings(
        db, world.attempt.id, now_fn=lambda: finalization_instant
    )

    assert webcam.status is RecordingStatus.FAILED
    assert webcam.ended_at == finalization_instant
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


@pytest.mark.parametrize(
    "status", [RecordingStatus.PENDING, RecordingStatus.STARTING]
)
def test_pending_or_starting_recording_is_inconsistent_at_finalization(
    db, clock, status
):
    world = seed_world(db)
    webcam = add_recording(db, world.attempt.id, "webcam", status)

    with pytest.raises(InconsistentRecordingFinalizationStateError):
        finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)

    assert webcam.status is status
    assert webcam.ended_at is None
    assert world.attempt.status is AttemptStatus.IN_PROGRESS


def test_failed_and_completed_sources_keep_their_existing_state(db, clock):
    world = seed_world(db)
    old_end = BASE - timedelta(seconds=3)
    webcam = add_recording(db, world.attempt.id, "webcam", RecordingStatus.FAILED)
    screen = add_recording(
        db,
        world.attempt.id,
        "screen",
        RecordingStatus.COMPLETED,
        started_at=BASE - timedelta(minutes=1),
        ended_at=old_end,
    )

    finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)

    assert webcam.status is RecordingStatus.FAILED
    assert webcam.ended_at is None
    assert screen.status is RecordingStatus.COMPLETED
    assert screen.ended_at == old_end
    assert db.execute(
        select(func.count())
        .select_from(RecordingMetadata)
        .where(RecordingMetadata.attempt_id == world.attempt.id)
    ).scalar_one() == 2


def test_missing_recording_rows_are_not_created(db, clock):
    world = seed_world(db)

    finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)

    assert db.execute(
        select(func.count())
        .select_from(RecordingMetadata)
        .where(RecordingMetadata.attempt_id == world.attempt.id)
    ).scalar_one() == 0


def test_repeated_failed_recording_finalization_preserves_original_end_times(
    db, clock, monkeypatch
):
    world = seed_world(db)
    webcam = add_recording(db, world.attempt.id, "webcam", RecordingStatus.RECORDING)
    screen = add_recording(db, world.attempt.id, "screen", RecordingStatus.RECORDING)
    transaction_calls = []
    monkeypatch.setattr(db, "commit", lambda: transaction_calls.append("commit"))
    monkeypatch.setattr(db, "rollback", lambda: transaction_calls.append("rollback"))

    finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)
    original_ends = (webcam.ended_at, screen.ended_at)
    clock.advance(60)
    finalize_attempt_recordings(db, world.attempt.id, now_fn=clock)

    assert webcam.status is RecordingStatus.FAILED
    assert screen.status is RecordingStatus.FAILED
    assert (webcam.ended_at, screen.ended_at) == original_ends == (BASE, BASE)
    assert transaction_calls == []
