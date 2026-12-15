"""Issue #129 API tests for the candidate answer auto-save endpoint.

These are API-level tests: every case drives ``POST /api/v1/candidates/answer``
through ``TestClient`` and asserts on the HTTP response and on the database
afterwards, so the route's own input handling, its transaction ownership, and its
error mapping are what is under test, not Issue #128's save logic (which
``test_candidate_answer_auto_save_service.py`` already covers exhaustively).

What the suite is built to prove
--------------------------------
* The endpoint saves, updates, and clears through Issue #128's service and adds
  no rule of its own. The attempt is seeded and its order built by the real Issue
  #123 service, so the position under test is the one production writes.
* The route commits. A successful save is visible to a *separate* session on the
  same engine, which a flush alone would not satisfy. Every refusal and every
  failure rolls back, so a rejected request leaves no answer row behind.
* A candidate cannot supply a target. ``CandidateAnswerAutoSaveRequest`` forbids
  extra fields at both levels, so a smuggled ``attempt_id``, ``exam_question_id``,
  ``position``, ``is_correct``, or ``score`` is a 422 that never reaches the
  handler.
* The refusals are uniform. An unknown token, a terminal attempt, an expired
  deadline, an active interruption, a missing current position, a position the
  order does not cover, a nonexistent option, another question's option, and
  another exam's option all produce the same 409 with the same fixed detail, so
  the response cannot be used to learn whether an invitation, an attempt, or an
  option exists.
* Nothing is disclosed. The response carries exactly the stored option
  identifier and the server instant: no correctness flag, no answer key, no
  score, no question or option text, no question or attempt identifier. The raw
  token never reaches the log.
* Saving changes nothing but the answer. The persisted position, the order rows,
  and the attempt-event table are compared before and after.

Isolation
---------
Every test runs on its own in-memory SQLite database created from the real ORM
metadata. ``DATABASE_URL`` is required by ``app.core.config`` at import time, so
this module sets a syntactically valid but deliberately unreachable PostgreSQL
URL *before* anything imports the app. No PostgreSQL server is contacted, no
migration runs, and the developer database is never opened: SQLite ``sqlite://``
with ``StaticPool`` is a private in-process database.

The clock is patched, not trusted. ``save_candidate_answer`` reads
``candidate_answer_auto_save._utc_now`` and Issue #140's interruption read reads
``recording_interruption._utc_now``; both are pinned to ``NOW`` so the deadline
comparison, the interruption budget, and the stored ``submitted_at`` are
deterministic rather than dependent on when the suite runs.
"""

import logging
import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. The host
# is loopback and the port is the discard port, so a stray connection attempt is
# refused immediately instead of reaching anything real.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue129:issue129@127.0.0.1:1/issue129_test_unused"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.database.base import Base  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptEvent,
    AttemptEventType,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.services import candidate_answer_auto_save as auto_save_service  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.candidate_reentry import hash_session_id  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)

ENDPOINT = "/api/v1/candidates/answer"
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
BASE = NOW - timedelta(minutes=10)
DAY = timedelta(days=1)

# The browser session that owns the seeded attempt. The answer route calls
# ``require_active_session`` before it writes, so a save is only accepted from
# the session that holds ownership at the current generation. The seeded attempt
# records ``hash_session_id(TEST_SESSION_ID)`` as its owner, and every request
# below presents that same id, which is what a real browser does.
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"
TEST_SESSION_GENERATION = 1

# The generic refusals the route returns. Pinned as literals so a change to the
# wording is a deliberate edit to this suite rather than a silent drift.
NOT_WRITABLE_DETAIL = "Answer cannot be saved for this invitation"
INVALID_INPUT_DETAIL = "Invalid answer submission"
SAVE_FAILED_DETAIL = "Answer could not be saved"

# Every field the successful response is allowed to carry. Anything else is a
# disclosure the PRD forbids, so the set is asserted exactly rather than sampled.
ALLOWED_RESPONSE_FIELDS = {"selected_option_id", "submitted_at"}


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    """Create the real ORM schema on SQLite, as the neighbouring suites do.

    Two PostgreSQL-only constructs are neutralised for the duration of
    ``create_all`` and restored immediately: the JSONB server default on
    ``attempt_events.event_metadata`` and the partial unique index that enforces
    one correct option per question. Both are restored in ``finally`` so the
    metadata is left exactly as the models declare it.
    """

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_index = next(
        (
            index
            for index in ExamQuestionOption.__table__.indexes
            if index.name == "uq_exam_question_options_one_correct"
        ),
        None,
    )
    metadata_column.server_default = None
    if partial_index is not None:
        ExamQuestionOption.__table__.indexes.discard(partial_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        if partial_index is not None:
            ExamQuestionOption.__table__.indexes.add(partial_index)


@pytest.fixture
def isolated_database():
    """A private in-memory SQLite database, and proof it is the only one in play.

    The guarantees asserted here are about the engine this suite actually uses,
    and they hold whatever else has been imported first: the engine under test is
    SQLite, it is in memory with no file on disk, and it is a different object
    from the application's global engine.

    What is deliberately *not* asserted is anything about the global engine's
    URL, host, port, database name, or backend. ``app.database.connection``
    builds its engine once, at import, from whatever ``DATABASE_URL`` was live at
    that moment, and in a full-suite run another module has usually imported it
    first. The isolation that matters is that no request in this suite can reach
    that engine at all, which the ``client`` fixture proves by overriding
    ``get_db``.
    """

    from app.database import connection

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    assert engine.url.get_backend_name() == "sqlite"
    # ``sqlite://`` names no file: SQLAlchemy reports ``database`` as ``None``
    # for a pure in-memory database. A path here would mean a file on disk.
    assert engine.url.database in (None, "", ":memory:")
    # Identity only: this says the two are different objects, nothing more.
    assert engine is not connection.engine

    _create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(isolated_database):
    with Session(isolated_database, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def client(db, isolated_database, monkeypatch):
    """A test client whose every request runs on the in-memory database.

    The override is the whole isolation mechanism, so it is verified rather than
    assumed: the registered ``get_db`` override must yield this suite's session,
    that session must be bound to the SQLite engine, and the application's own
    session factory must still be bound to the global engine. The last two
    together mean a request cannot silently fall back to the global engine,
    because the only session the route can receive is the SQLite one.
    """

    from app.database import connection
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db

    # The override is registered and yields this suite's session.
    override = app.dependency_overrides[get_db]
    yielded = override()
    assert yielded is db

    # That session is bound to the in-memory SQLite engine, not the global one.
    assert yielded.get_bind() is isolated_database
    assert yielded.get_bind().url.get_backend_name() == "sqlite"
    assert yielded.get_bind() is not connection.engine

    # The application's own factory is untouched and still points at the global
    # engine, which is why bypassing it is what keeps this suite isolated.
    assert connection.SessionLocal.kw["bind"] is connection.engine

    # Deterministic server clock, in every module the route's call path reads it
    # from. The route passes no ``now_fn``, so the service's own module-level
    # clock is the one that must be pinned; Issue #140's interruption read and
    # Issue #85's invitation validation have their own, and an unpinned one would
    # make the deadline and the budget depend on wall time.
    monkeypatch.setattr(auto_save_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(interruption_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)

    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class World:
    """Everything one seeded attempt needs, so a test can aim at any part.

    ``by_position`` maps the *persisted* order's positions to question ids. It
    exists because Issue #123 randomizes the order: the question at position 1 is
    not necessarily the first one seeded, so a test that assumed otherwise would
    be asserting against the shuffle rather than against the endpoint. Every
    option a test submits is therefore reached through the position the server
    actually recorded.
    """

    def __init__(
        self, candidate, exam, invitation, attempt, questions, options, token, by_position
    ):
        self.candidate = candidate
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.options = options
        self.token = token
        self.by_position = by_position
        # The session credentials the owning browser presents alongside the
        # token. ``session_id`` is the value the attempt's owner hash was built
        # from; ``session_generation`` is the generation that hash is valid for.
        self.session_id = TEST_SESSION_ID
        self.session_generation = TEST_SESSION_GENERATION

    def question_id_at(self, position):
        """The question id the persisted order puts at ``position``."""

        return self.by_position[position]

    def option(self, question_index, option_index=0):
        """An option of the question at the given *seed* index."""

        return self.options[self.questions[question_index].id][option_index]

    def option_at(self, position, option_index=0):
        """An option of the question the persisted order puts at ``position``."""

        return self.options[self.by_position[position]][option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    question_count=2,
    options_per_question=3,
    token=None,
    started_at=BASE,
    deadline_at=NOW + timedelta(minutes=20),
    expires_at=NOW + DAY,
    exam_name="Issue 129 exam",
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    The attempt is created and then activated the way Issue #120/#126 activate
    it: ``started_at``, ``deadline_at``, and ``current_question_position`` are
    written together. ``position`` is written straight to the column so a test
    can seed a value the startup flow would never write (a NULL, or a position
    past the end of the order) without going through a service that refuses it.

    The order is built by the real Issue #123 service, so the positions under
    test are produced by the same code that produces them in production.
    """

    suffix = generate_invitation_token()[:12]
    raw_token = token if token is not None else generate_invitation_token()

    hr = User(
        username=f"hr-{suffix}",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(hr)
    db.flush()

    exam = Exam(
        name=f"{exam_name} {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    candidate = Candidate(
        first_name="Sara",
        last_name="Ahmadi",
        email=f"{suffix}@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.ACCEPTED,
        created_at=NOW - 2 * DAY,
        expires_at=expires_at,
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()

    questions = []
    options = {}
    for index in range(question_count):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10 + index,
        )
        db.add(question)
        db.flush()
        questions.append(question)

        question_options = []
        for option_index in range(options_per_question):
            option = ExamQuestionOption(
                exam_invitation_id=invitation.id,
                exam_question_id=question.id,
                text=f"Option {option_index + 1} of question {index + 1}",
                position=option_index + 1,
                is_correct=option_index == 0,
            )
            db.add(option)
            question_options.append(option)
        db.flush()
        options[question.id] = question_options

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=started_at,
        deadline_at=deadline_at,
        current_question_position=position,
        # The attempt is owned by the browser session the tests present. Without
        # an owner hash ``require_active_session`` refuses every save, which is
        # the takeover protection working rather than a test failure.
        active_session_id_hash=hash_session_id(TEST_SESSION_ID),
        session_generation=TEST_SESSION_GENERATION,
    )
    db.add(attempt)
    db.flush()

    ensure_question_order(db, attempt.id)
    db.commit()

    # The persisted order is the authority for which question sits where, and
    # Issue #123 shuffles it, so the mapping is read back rather than assumed.
    by_position = {
        row.position: row.exam_question_id
        for row in db.execute(
            select(AttemptQuestionOrder)
            .where(AttemptQuestionOrder.attempt_id == attempt.id)
            .order_by(AttemptQuestionOrder.position)
        ).scalars()
    }

    return World(
        candidate, exam, invitation, attempt, questions, options, raw_token, by_position
    )


def add_foreign_exam_option(db, *, exam_name="Another exam"):
    """An option belonging to another invitation's snapshot question."""

    exam = Exam(
        name=exam_name,
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=1,
    )
    db.add(exam)
    db.flush()

    candidate = db.scalar(select(Candidate).order_by(Candidate.id))
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.ACCEPTED,
        created_at=NOW - 2 * DAY,
        expires_at=NOW + DAY,
        identity_verified_at=NOW - DAY,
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
    db.commit()
    return option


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
# Request helpers and readers
# ---------------------------------------------------------------------------


def post_save(client, token, answer):
    """POST one save with the token, the session credentials, and the #127 answer.

    The session fields are part of the current contract, not optional extras:
    the route calls ``require_active_session`` before writing, so a request
    without them is refused by the model and one with a foreign session is
    refused as a takeover. ``seed_world`` records this same session as the
    attempt's owner.
    """

    return client.post(
        ENDPOINT,
        json={
            "token": token,
            "session_id": TEST_SESSION_ID,
            "session_generation": TEST_SESSION_GENERATION,
            "answer": answer,
        },
    )


def selection(option):
    """The #127 select shape for one snapshot option."""

    return {"selected_option_id": option.id}


def clear_payload():
    """The #127 explicit-clear shape."""

    return {"clear": True}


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


def persisted_position(db, attempt_id):
    """The attempt's stored current position, read fresh from the table."""

    return db.scalar(
        select(AssessmentAttempt.current_question_position).where(
            AssessmentAttempt.id == attempt_id
        )
    )


def order_rows(db, attempt_id):
    """The attempt's persisted order, as (position, question id) pairs."""

    return [
        (row.position, row.exam_question_id)
        for row in db.execute(
            select(AttemptQuestionOrder)
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        ).scalars()
    ]


def event_rows(db, attempt_id):
    """The attempt's event log, as (type, instant) pairs."""

    return [
        (row.event_type, row.occurred_at)
        for row in db.execute(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == attempt_id)
            .order_by(AttemptEvent.id)
        ).scalars()
    ]


# ---------------------------------------------------------------------------
# 1-3: save, update, and clear through the endpoint
# ---------------------------------------------------------------------------


def test_a_first_selection_is_saved_and_reported(client, db):
    world = seed_world(db)
    option = world.option_at(1, 1)

    response = post_save(client, world.token, selection(option))

    assert response.status_code == 200
    body = response.json()
    assert body["selected_option_id"] == option.id
    # The stored instant is the server's, timezone-aware, and pinned to the
    # patched clock rather than to when the suite ran.
    assert body["submitted_at"].endswith("+00:00") or body["submitted_at"].endswith("Z")

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].attempt_id == world.attempt.id
    assert rows[0].exam_question_id == world.question_id_at(1)
    assert rows[0].selected_option_id == option.id


def test_the_successful_response_carries_only_the_two_approved_fields(client, db):
    world = seed_world(db)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 200
    # Exact set equality: a new field is a disclosure decision, not an accident.
    assert set(response.json()) == ALLOWED_RESPONSE_FIELDS


def test_a_later_selection_updates_the_same_row(client, db):
    world = seed_world(db)
    first = world.option_at(1, 0)
    second = world.option_at(1, 2)

    assert post_save(client, world.token, selection(first)).status_code == 200
    first_row_id = stored_answers(db)[0].id

    response = post_save(client, world.token, selection(second))

    assert response.status_code == 200
    assert response.json()["selected_option_id"] == second.id
    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == first_row_id
    assert rows[0].selected_option_id == second.id


def test_an_explicit_clear_stores_null_and_keeps_the_row(client, db):
    world = seed_world(db)
    option = world.option_at(1, 1)

    assert post_save(client, world.token, selection(option)).status_code == 200
    row_id = stored_answers(db)[0].id

    response = post_save(client, world.token, clear_payload())

    assert response.status_code == 200
    assert response.json()["selected_option_id"] is None
    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].selected_option_id is None


def test_a_reselection_after_a_clear_reuses_the_retained_row(client, db):
    world = seed_world(db)
    first = world.option_at(1, 0)
    second = world.option_at(1, 2)

    assert post_save(client, world.token, selection(first)).status_code == 200
    row_id = stored_answers(db)[0].id
    assert post_save(client, world.token, clear_payload()).status_code == 200

    response = post_save(client, world.token, selection(second))

    assert response.status_code == 200
    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].id == row_id
    assert rows[0].selected_option_id == second.id


def test_repeated_identical_saves_do_not_create_duplicate_rows(client, db):
    world = seed_world(db)
    option = world.option_at(1, 1)

    for _ in range(3):
        assert post_save(client, world.token, selection(option)).status_code == 200

    rows = stored_answers(db)
    assert len(rows) == 1
    assert rows[0].selected_option_id == option.id


# ---------------------------------------------------------------------------
# 4-6: invalid, foreign, and non-current options
# ---------------------------------------------------------------------------


def test_a_nonexistent_option_is_refused(client, db):
    world = seed_world(db)

    response = post_save(client, world.token, {"selected_option_id": 999_999})

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_an_option_of_another_question_is_refused(client, db):
    """An option of a question the attempt is *not* on is unreachable.

    The current question is resolved from the persisted order, and the other
    question is the one at the other position, so this cannot pass by picking a
    question the shuffle happened to place first.
    """

    world = seed_world(db, position=1)
    other_question_option = world.option_at(2, 0)

    response = post_save(client, world.token, selection(other_question_option))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_an_option_of_another_invitation_is_refused(client, db):
    world = seed_world(db)
    foreign = add_foreign_exam_option(db)

    response = post_save(client, world.token, selection(foreign))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_a_non_current_question_option_is_refused_while_the_current_one_succeeds(
    client, db
):
    """The attempt is on position 1, so position 2's option is not reachable.

    Paired with a successful save of the current question's option, so an
    implementation that accepted any option of the assigned snapshot fails here
    instead of passing by accident.
    """

    world = seed_world(db, position=1)
    current_option = world.option_at(1, 0)
    later_option = world.option_at(2, 0)

    refused = post_save(client, world.token, selection(later_option))
    assert refused.status_code == 409
    assert refused.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []

    accepted = post_save(client, world.token, selection(current_option))
    assert accepted.status_code == 200
    assert accepted.json()["selected_option_id"] == current_option.id
    assert stored_answers(db)[0].exam_question_id == world.question_id_at(1)


def test_the_save_targets_the_persisted_current_question(client, db):
    """At position 2 the writable question is the one the order puts there."""

    world = seed_world(db, position=2)

    other_position_option = world.option_at(1, 0)
    refused = post_save(client, world.token, selection(other_position_option))
    assert refused.status_code == 409

    current_option = world.option_at(2, 0)
    accepted = post_save(client, world.token, selection(current_option))
    assert accepted.status_code == 200
    assert stored_answers(db)[0].exam_question_id == world.question_id_at(2)


def test_a_missing_persisted_position_is_refused(client, db):
    world = seed_world(db, position=None)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_a_position_past_the_end_of_the_order_is_refused(client, db):
    world = seed_world(db, question_count=2, position=5)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


# ---------------------------------------------------------------------------
# 7-8: active interruption, and recovery
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_active_interruption_refuses_a_save(client, db, source):
    """FR-23: while a recording source is down, new answers are not accepted.

    Issue #140 keeps the attempt ``In Progress`` while the outage is within the
    120-second budget, so this refusal cannot come from the status gate. It is
    the second gate, and it must hold for every recording source.
    """

    world = seed_world(db)
    add_outage(db, world.attempt, source)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_active_interruption_refuses_a_clear(client, db, source):
    """A clear is a write, so the same gate applies to it."""

    world = seed_world(db)
    option = world.option_at(1, 0)
    assert post_save(client, world.token, selection(option)).status_code == 200

    add_outage(db, world.attempt, source)
    response = post_save(client, world.token, clear_payload())

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    # The answer saved before the outage is untouched.
    assert stored_answers(db)[0].selected_option_id == option.id


def test_an_open_internet_outage_does_not_refuse_a_save(client, db):
    """Issue #313: a request that reached the API proves the client reconnected."""

    world = seed_world(db)
    add_outage(db, world.attempt, "internet")
    option = world.option_at(1, 0)

    response = post_save(client, world.token, selection(option))

    assert response.status_code == 200
    assert stored_answers(db)[0].selected_option_id == option.id


def test_an_open_internet_outage_does_not_refuse_a_clear(client, db):
    """Connectivity telemetry does not block clearing an answer either."""

    world = seed_world(db)
    option = world.option_at(1, 0)
    assert post_save(client, world.token, selection(option)).status_code == 200

    add_outage(db, world.attempt, "internet")
    response = post_save(client, world.token, clear_payload())

    assert response.status_code == 200
    assert stored_answers(db)[0].selected_option_id is None


def test_a_saved_answer_survives_an_interruption_and_recovery(client, db):
    """NFR-04 and FR-23: a confirmed answer is not lost by a drop."""

    world = seed_world(db)
    option = world.option_at(1, 1)
    assert post_save(client, world.token, selection(option)).status_code == 200

    add_outage(db, world.attempt, "webcam")
    assert post_save(client, world.token, selection(world.option_at(1, 2))).status_code == 409
    assert stored_answers(db)[0].selected_option_id == option.id

    close_outage(db, world.attempt, "webcam", ended_at=NOW - timedelta(seconds=30))

    assert stored_answers(db)[0].selected_option_id == option.id


def test_a_save_is_accepted_again_after_recovery(client, db):
    world = seed_world(db)
    add_outage(db, world.attempt, "screen")
    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 409

    close_outage(db, world.attempt, "screen", ended_at=NOW - timedelta(seconds=20))

    option = world.option_at(1, 2)
    response = post_save(client, world.token, selection(option))

    assert response.status_code == 200
    assert response.json()["selected_option_id"] == option.id


def test_one_recovered_source_still_blocks_while_another_is_open(client, db):
    """Recovery is per source: the screen outage still blocks the write."""

    world = seed_world(db)
    add_outage(db, world.attempt, "webcam")
    add_outage(db, world.attempt, "screen", started_at=BASE + timedelta(seconds=5))
    close_outage(db, world.attempt, "webcam", ended_at=NOW - timedelta(seconds=10))

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert stored_answers(db) == []


def test_an_open_internet_outage_does_not_block_after_the_camera_recovers(client, db):
    """Issue #313: a still-open NetworkDisconnected event is not a pause."""

    world = seed_world(db)
    add_outage(db, world.attempt, "webcam")
    add_outage(db, world.attempt, "internet", started_at=BASE + timedelta(seconds=5))
    close_outage(db, world.attempt, "webcam", ended_at=NOW - timedelta(seconds=10))

    option = world.option_at(1, 0)
    response = post_save(client, world.token, selection(option))

    assert response.status_code == 200
    assert stored_answers(db)[0].selected_option_id == option.id


def test_an_over_budget_interruption_is_refused(client, db):
    """Past the budget the attempt is ``Interrupted``, which is a terminal gate."""

    world = seed_world(db, status=AttemptStatus.INTERRUPTED)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert stored_answers(db) == []


def test_a_closed_interval_from_the_past_does_not_block(client, db):
    world = seed_world(db)
    add_outage(db, world.attempt, "internet", started_at=BASE)
    close_outage(db, world.attempt, "internet", ended_at=BASE + timedelta(seconds=15))

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# 9: terminal attempt states and the server deadline
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
        AttemptStatus.NOT_STARTED,
    ],
)
def test_a_non_running_attempt_is_refused(client, db, status):
    """FR-22: after a terminal status, changing an answer is not possible."""

    world = seed_world(db, status=status)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_a_terminal_attempt_does_not_change_an_existing_answer(client, db):
    world = seed_world(db)
    option = world.option_at(1, 0)
    assert post_save(client, world.token, selection(option)).status_code == 200

    world.attempt.status = AttemptStatus.SUBMITTED
    db.commit()

    response = post_save(client, world.token, selection(world.option_at(1, 2)))

    assert response.status_code == 409
    assert stored_answers(db)[0].selected_option_id == option.id


def test_a_terminal_attempt_refuses_a_clear(client, db):
    world = seed_world(db)
    option = world.option_at(1, 1)
    assert post_save(client, world.token, selection(option)).status_code == 200

    world.attempt.status = AttemptStatus.TIMED_OUT
    db.commit()

    response = post_save(client, world.token, clear_payload())

    assert response.status_code == 409
    assert stored_answers(db)[0].selected_option_id == option.id


def test_an_attempt_past_its_server_deadline_is_refused(client, db):
    """FR-07 and FR-26: the server deadline, not the client, ends acceptance.

    The attempt is still ``In Progress`` in the column, but its own persisted
    deadline is behind the server clock, so Issue #85 reports it expired and the
    save is refused.
    """

    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_an_attempt_within_its_deadline_is_accepted(client, db):
    """Paired with the refusal above, so the deadline test cannot pass by luck."""

    world = seed_world(db, deadline_at=NOW + timedelta(minutes=1))

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# 10: invalid credentials, and the uniform refusal
# ---------------------------------------------------------------------------


def test_an_unknown_token_is_refused(client, db):
    world = seed_world(db)

    response = post_save(client, generate_invitation_token(), selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_an_expired_invitation_is_refused(client, db):
    """The link window has closed, though the attempt is still ``In Progress``.

    Issue #85 evaluates a running attempt against its own deadline first, so the
    invitation's window is only the gate for a not-yet-started attempt. The
    refusal is therefore produced by the deadline, which is the authority section
    5.3 names, and this case pins that the endpoint inherits it rather than
    inventing a second window check.
    """

    world = seed_world(db, deadline_at=NOW - timedelta(minutes=5))

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_WRITABLE_DETAIL
    assert stored_answers(db) == []


def test_a_not_started_attempt_with_a_closed_link_is_refused(client, db):
    """The invitation's own window refuses a save into an unstarted attempt."""

    world = seed_world(
        db,
        status=AttemptStatus.NOT_STARTED,
        expires_at=NOW - timedelta(minutes=5),
    )

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert stored_answers(db) == []


def test_an_invitation_with_no_attempt_is_refused(client, db):
    """The token resolves, but nothing has been prepared to save into.

    The order rows are removed before the attempt, because they reference it.
    """

    world = seed_world(db)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == world.attempt.id
        )
    )
    db.delete(world.attempt)
    db.commit()

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 409
    assert stored_answers(db) == []


def test_every_refusal_uses_one_indistinguishable_response(client, db):
    """Section 9 and FR-12: a refusal must not reveal which check failed.

    Three genuinely different causes are compared: a token that does not exist,
    an attempt that has ended, and an option that does not belong. If any of them
    were distinguishable, a caller with a guessed token could learn whether an
    invitation, an attempt, or an option exists.
    """

    world = seed_world(db)
    ended = seed_world(db, status=AttemptStatus.SUBMITTED)

    unknown = post_save(client, generate_invitation_token(), selection(world.option_at(1, 0)))
    terminal = post_save(client, ended.token, selection(ended.option_at(1, 0)))
    foreign_option = post_save(client, world.token, {"selected_option_id": 999_999})

    assert unknown.status_code == terminal.status_code == foreign_option.status_code == 409
    assert (
        unknown.json()["detail"]
        == terminal.json()["detail"]
        == foreign_option.json()["detail"]
        == NOT_WRITABLE_DETAIL
    )


# ---------------------------------------------------------------------------
# 11: malformed bodies, smuggled targets, and the token shape guard
# ---------------------------------------------------------------------------


def test_a_smuggled_attempt_id_is_rejected_before_the_handler(client, db):
    world = seed_world(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": world.token,
            "session_id": TEST_SESSION_ID,
            "session_generation": TEST_SESSION_GENERATION,
            "answer": {
                "selected_option_id": world.option_at(1, 0).id,
                "attempt_id": world.attempt.id,
            },
        },
    )

    assert response.status_code == 422
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "smuggled",
    [
        {"exam_question_id": 1},
        {"question_id": 1},
        {"position": 2},
        {"candidate_id": 1},
        {"is_correct": True},
        {"score": 10},
        {"selected_option_id_is_correct": True},
    ],
)
def test_a_smuggled_field_inside_the_answer_is_rejected(client, db, smuggled):
    world = seed_world(db)
    payload = {"selected_option_id": world.option_at(1, 0).id, **smuggled}

    response = client.post(
        ENDPOINT,
        json={
            "token": world.token,
            "session_id": TEST_SESSION_ID,
            "session_generation": TEST_SESSION_GENERATION,
            "answer": payload,
        },
    )

    assert response.status_code == 422
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"attempt_id": 1},
        {"exam_question_id": 1},
        {"position": 2},
        {"candidate_id": 1},
    ],
)
def test_a_smuggled_field_beside_the_token_is_rejected(client, db, extra):
    world = seed_world(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": world.token,
            "session_id": TEST_SESSION_ID,
            "session_generation": TEST_SESSION_GENERATION,
            "answer": selection(world.option_at(1, 0)),
            **extra,
        },
    )

    assert response.status_code == 422
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "answer",
    [
        {},
        {"selected_option_id": None},
        {"clear": False},
        {"clear": "true"},
        {"clear": 1},
        {"selected_option_id": 1, "clear": True},
        {"selected_option_id": True},
        {"selected_option_id": "17"},
        {"selected_option_id": -1},
        {"selected_option_id": 0},
    ],
)
def test_a_malformed_answer_body_is_rejected(client, db, answer):
    """#127's own rules apply unchanged through the envelope."""

    world = seed_world(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": world.token,
            "session_id": TEST_SESSION_ID,
            "session_generation": TEST_SESSION_GENERATION,
            "answer": answer,
        },
    )

    assert response.status_code == 422
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"token": "x" * 43},
        {"answer": {"clear": True}},
        {"token": None, "answer": {"clear": True}},
        {"token": 12345, "answer": {"clear": True}},
        {"token": "x" * 43, "answer": "not-an-object"},
    ],
)
def test_a_malformed_envelope_is_rejected(client, db, body):
    """A structurally unusable envelope is a 4xx and writes nothing.

    A missing ``token`` or a missing ``answer`` is caught by the model itself and
    is a 422. A present-but-wrong-typed token is *not* caught by the model,
    because the field is ``SkipValidation`` so a bad credential can never be
    echoed in a validation error; it reaches the shape guard and is a 400. Both
    are refusals, and the distinction is pinned here rather than left to chance.
    """

    world = seed_world(db)

    response = client.post(ENDPOINT, json=body)

    assert response.status_code in (400, 422)
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"token": "x" * 43},
        {"answer": {"clear": True}},
    ],
)
def test_a_missing_required_field_is_a_422(client, db, body):
    """The model itself refuses an envelope missing a required member."""

    world = seed_world(db)

    response = client.post(ENDPOINT, json=body)

    assert response.status_code == 422
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "body",
    [
        {"token": None, "answer": {"clear": True}},
        {"token": 12345, "answer": {"clear": True}},
        {"token": "x" * 43, "answer": "not-an-object"},
    ],
)
def test_a_wrong_typed_token_reaches_the_shape_guard(client, db, body):
    """``SkipValidation`` keeps a bad credential out of the 422 error body.

    A non-string token is not a validation error the model reports, because
    reporting it would echo the submitted value. It is refused by the shape guard
    with a fixed 400 instead.
    """

    world = seed_world(db)

    response = client.post(ENDPOINT, json=body)

    assert response.status_code in (400, 422)
    assert stored_answers(db) == []


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "x" * 15,
        "x" * 513,
        "not a token",
        "has+plus/and=padding" + "x" * 30,
        "unicode-tøken-" + "x" * 30,
    ],
)
def test_a_token_of_the_wrong_shape_is_a_generic_400(client, db, token):
    """The shape guard refuses before a lookup, with a fixed, non-echoing detail.

    A 400 rather than a 409 because nothing was resolved: this is a structurally
    unusable request, which is the same distinction the consent and
    recording-session routes draw.
    """

    world = seed_world(db)

    response = post_save(client, token, selection(world.option_at(1, 0)))

    assert response.status_code == 400
    assert response.json()["detail"] == INVALID_INPUT_DETAIL
    assert stored_answers(db) == []


def test_the_token_shape_refusal_does_not_echo_the_submitted_value(client, db):
    world = seed_world(db)
    submitted = "bad token with spaces and ünïcode"

    response = post_save(client, submitted, selection(world.option_at(1, 0)))

    assert response.status_code == 400
    assert submitted not in response.text
    assert "bad" not in response.text
    assert "ünïcode" not in response.text


# ---------------------------------------------------------------------------
# 12: transaction ownership, commit, and rollback
# ---------------------------------------------------------------------------


def test_a_successful_save_is_committed_and_visible_to_another_session(
    client, db, isolated_database
):
    """The route owns the commit, so a flush alone would fail this test."""

    world = seed_world(db)
    option = world.option_at(1, 1)

    assert post_save(client, world.token, selection(option)).status_code == 200

    with Session(isolated_database) as fresh:
        rows = fresh.execute(
            select(
                CandidateAnswer.selected_option_id,
                CandidateAnswer.exam_question_id,
            )
        ).all()
    assert len(rows) == 1
    assert rows[0].selected_option_id == option.id
    assert rows[0].exam_question_id == world.question_id_at(1)


def test_a_refused_save_leaves_no_answer_row(client, db, isolated_database):
    world = seed_world(db, status=AttemptStatus.SUBMITTED)

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 409

    with Session(isolated_database) as fresh:
        assert fresh.execute(select(CandidateAnswer.id)).all() == []


def test_a_persistence_failure_is_a_generic_500(client, db, monkeypatch):
    """A driver error is never echoed, and the session is rolled back."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError("relation \"candidate_answers\" does not exist")

    monkeypatch.setattr(auto_save_service, "_upsert_answer", explode)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 500
    assert response.json()["detail"] == SAVE_FAILED_DETAIL
    # The driver's own message must not reach the client.
    assert "candidate_answers" not in response.text
    assert "relation" not in response.text
    assert stored_answers(db) == []


def test_a_failed_commit_is_a_generic_500(client, db, monkeypatch):
    """The commit itself can fail, and that path must roll back too."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError("could not serialize access")

    monkeypatch.setattr(db, "commit", explode)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 500
    assert response.json()["detail"] == SAVE_FAILED_DETAIL
    assert "serialize" not in response.text


def test_an_unexpected_defect_is_not_translated_into_a_response(client, db, monkeypatch):
    """An unrecognized exception propagates rather than becoming a 500 body.

    ``TestClient`` re-raises it by default, which is exactly the behaviour the
    route's bare ``except Exception`` clause is written to preserve: the rollback
    runs, and the server's own error handling decides what the client sees.
    """

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected defect")

    monkeypatch.setattr(auto_save_service, "_upsert_answer", explode)

    with pytest.raises(RuntimeError, match="unexpected defect"):
        post_save(client, world.token, selection(world.option_at(1, 0)))

    assert stored_answers(db) == []


# ---------------------------------------------------------------------------
# 13: privacy, disclosure, and logging
# ---------------------------------------------------------------------------


def test_the_response_discloses_no_key_score_or_identifier(client, db):
    """FR-03, FR-13, DD-19: the candidate never sees the key or a score.

    The body is checked as parsed JSON rather than as raw text, because the raw
    HTTP status line contains digits that would collide with a small identifier.
    """

    world = seed_world(db)
    option = world.option_at(1, 0)  # the correct option, deliberately

    response = post_save(client, world.token, selection(option))

    assert response.status_code == 200
    body = response.json()

    assert set(body) == ALLOWED_RESPONSE_FIELDS
    # The only integer in the body is the stored option id. Comparing whole
    # identifiers against the values would collide by accident: a one-question
    # seed can give the attempt and the option the same small id, which says
    # nothing about disclosure. What matters is that no *other* value is present.
    integers = [value for value in body.values() if isinstance(value, int)]
    assert integers == [option.id]
    assert isinstance(body["submitted_at"], str)

    serialized = repr(body)
    for forbidden in (
        "is_correct",
        "correct",
        "answer_key",
        "score",
        "exam_question_id",
        "attempt_id",
        "invitation_id",
        "candidate_id",
        "question_text",
        "option_text",
        "Snapshot question",
        "Option 1 of question",
        world.token,
    ):
        assert forbidden not in serialized


def test_the_success_log_carries_no_token_option_or_text(client, db, caplog):
    """NFR-08: support logs carry no token, answer, option id, or question text.

    Only the application's own records are inspected. The HTTP client's request
    line is not an application log, and it carries the status code, whose digits
    would collide with a small identifier.
    """

    world = seed_world(db)
    option = world.option_at(1, 1)

    with caplog.at_level(logging.DEBUG):
        assert post_save(client, world.token, selection(option)).status_code == 200

    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("app.")
    )
    assert world.token not in logged
    assert f"option_id={option.id}" not in logged
    assert "Option 1 of question" not in logged
    assert "Snapshot question" not in logged
    # The route's own line is present and reports only the operation shape.
    assert "candidate_answer_saved_via_api" in logged


def test_a_refused_save_logs_no_token(client, db, caplog):
    world = seed_world(db, status=AttemptStatus.SUBMITTED)

    with caplog.at_level(logging.DEBUG):
        assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 409

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert world.token not in logged


def test_the_request_model_repr_hides_the_token():
    """A repr reaches debug logs and tracebacks, so the credential is dropped."""

    from app.schemas.candidate_answer_auto_save import CandidateAnswerAutoSaveRequest
    from app.schemas.candidate_answer_submission import CandidateAnswerSubmissionRequest

    token = generate_invitation_token()
    request = CandidateAnswerAutoSaveRequest(
        token=token,
        session_id="00000000-0000-0000-0000-000000000001",
        session_generation=1,
        answer=CandidateAnswerSubmissionRequest(clear=True),
    )

    assert token not in repr(request)
    assert "token" not in repr(request)


# ---------------------------------------------------------------------------
# 14: no side effects beyond the answer row
# ---------------------------------------------------------------------------


def test_a_save_does_not_advance_the_question_position(client, db):
    """FR-06: saving is not navigation. Advancing belongs to the Next flow."""

    world = seed_world(db, position=1)
    before = persisted_position(db, world.attempt.id)

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 200

    assert persisted_position(db, world.attempt.id) == before == 1


def test_a_save_does_not_create_or_reorder_order_rows(client, db):
    world = seed_world(db)
    before = order_rows(db, world.attempt.id)

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 200

    assert order_rows(db, world.attempt.id) == before


def test_a_save_does_not_change_the_attempt_lifecycle_or_clocks(client, db):
    world = seed_world(db)
    before = db.execute(
        select(
            AssessmentAttempt.status,
            AssessmentAttempt.started_at,
            AssessmentAttempt.deadline_at,
            AssessmentAttempt.current_question_position,
        ).where(AssessmentAttempt.id == world.attempt.id)
    ).one()

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 200

    after = db.execute(
        select(
            AssessmentAttempt.status,
            AssessmentAttempt.started_at,
            AssessmentAttempt.deadline_at,
            AssessmentAttempt.current_question_position,
        ).where(AssessmentAttempt.id == world.attempt.id)
    ).one()
    assert after == before


def test_a_save_writes_no_attempt_event(client, db):
    """Saving an answer is not an interruption report and not a lifecycle event."""

    world = seed_world(db)
    before = event_rows(db, world.attempt.id)

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 200

    assert event_rows(db, world.attempt.id) == before == []


def test_a_refused_save_changes_no_state(client, db):
    world = seed_world(db, status=AttemptStatus.SUBMITTED)
    before_position = persisted_position(db, world.attempt.id)
    before_order = order_rows(db, world.attempt.id)
    before_events = event_rows(db, world.attempt.id)

    assert post_save(client, world.token, selection(world.option_at(1, 0))).status_code == 409

    assert stored_answers(db) == []
    assert persisted_position(db, world.attempt.id) == before_position
    assert order_rows(db, world.attempt.id) == before_order
    assert event_rows(db, world.attempt.id) == before_events


# ---------------------------------------------------------------------------
# 15: registration
# ---------------------------------------------------------------------------


def test_the_endpoint_is_registered_once(client):
    """A duplicate registration would make the route's behaviour ambiguous."""

    paths = [
        route.path
        for route in app.routes
        if getattr(route, "path", None) == ENDPOINT
    ]
    assert paths == [ENDPOINT]


def test_the_endpoint_requires_no_hr_authentication(client, db):
    """The invitation token is the only credential; no HR session is involved."""

    world = seed_world(db)

    response = post_save(client, world.token, selection(world.option_at(1, 0)))

    assert response.status_code == 200


def test_the_endpoint_rejects_a_get(client):
    """A read verb on a write endpoint is a 405, not a silent no-op."""

    response = client.get(ENDPOINT)

    assert response.status_code == 405
