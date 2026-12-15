"""Issue #131 API tests for the candidate next-question endpoint.

These are API-level tests: every case drives ``POST
/api/v1/candidates/next-question`` through ``TestClient`` and asserts on the
HTTP response, so the route's own resolution order, its transaction ownership,
and its error mapping are what is under test, not Issue #130's navigation
decision or Issue #124's read (which their own suites already cover).

What the suite is built to prove
--------------------------------
* A valid candidate advances by exactly one persisted position, and the question
  returned is the one at the *new* position, not the one they just left.
* The persisted ``AssessmentAttempt.current_question_position`` is the only
  authority for where the candidate is. The attempt is seeded through the real
  Issue #123 ordering service, so the positions under test are the ones
  production writes.
* A candidate cannot supply a position or an attempt id.
  ``InvitationValidationRequest`` forbids extra fields, so
  ``{"token": ..., "position": 3}`` is a 422 and never reaches the handler.
* Navigation is one-way. No request moves the position backwards, and the module
  exposes no previous-question route.
* An unanswered current question does not prevent navigation, and an existing
  answer is left exactly as it was.
* The final question is refused with 409, the position does not move, and the
  attempt is *not* submitted.
* Every terminal state and every individual interruption is refused, and a
  recovered interruption permits navigation again.
* The response carries only the approved envelope, and the raw token never
  reaches the log.
* The route commits exactly once on success and rolls back on every failure
  path.

Isolation
---------
Every test runs on its own in-memory SQLite database created from the real ORM
metadata. ``DATABASE_URL`` is required by ``app.core.config`` at import time, so
this module sets a syntactically valid but deliberately unreachable PostgreSQL
URL *before* anything imports the app, and the ``isolated_database`` fixture
asserts that the configured engine is not the engine under test. No PostgreSQL
server is contacted, no migration runs, and the developer database is never
opened.

Concurrency, and what these tests do not prove
----------------------------------------------
Issue #130's compare-and-swap is what prevents two concurrent requests from
advancing twice, and this suite reuses it rather than re-testing it. SQLite
treats ``SELECT ... FOR UPDATE`` as a no-op, so nothing here exercises
PostgreSQL row-lock blocking, and no test in this module claims to. The
concurrency-related cases below assert the *observable* API behaviour: a
sequential retry advances again (navigation is not idempotent), and a request
whose captured position is already stale is refused with 409 and leaves the
position one step forward, not two. The deterministic interleaving that proves
the mechanism lives in
``test_candidate_next_question_navigation_service.py``.
"""

import logging
import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. The value
# is deliberately unreachable: loopback host, discard port, so a stray connection
# attempt is refused immediately instead of reaching anything real.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue131:issue131@127.0.0.1:1/issue131_test_unused"
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from datetime import datetime, timedelta, timezone  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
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
from app.schemas.invitation_validation import (  # noqa: E402
    CandidateSessionRequest,
    InvitationValidationRequest,
)
from app.services import (
    candidate_next_question_navigation as navigation_service,  # noqa: E402
)
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.candidate_reentry import hash_session_id  # noqa: E402

ENDPOINT = "/api/v1/candidates/next-question"
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
BASE = NOW - timedelta(minutes=5)

# The generic refusal the route returns for every unavailable state. Pinned as a
# literal so a change to the wording is a deliberate edit to this suite.
UNAVAILABLE_DETAIL = "Next question is not available for this invitation"
FAILED_DETAIL = "Next question could not be retrieved"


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

    What is deliberately *not* asserted is anything about the global engine's URL
    or backend. ``app.database.connection`` builds its engine once, at import,
    from whatever ``DATABASE_URL`` was live at that moment, so in a full-suite run
    it carries whichever URL the first importer set. The isolation that matters is
    that no request here can reach that engine at all, which the ``client``
    fixture proves by overriding ``get_db``.
    """

    from app.database import connection

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    assert engine.url.get_backend_name() == "sqlite"
    assert engine.url.database in (None, "", ":memory:")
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
    session factory must still be bound to the global engine. Together those mean
    a request cannot silently fall back to the global engine, because the only
    session the route can receive is the SQLite one.

    Three clocks are pinned, and all three are needed. Issue #85's deadline
    comparison reads ``invitation_validation._utc_now`` and Issue #140's
    interruption read reads ``recording_interruption._utc_now``; pinning those two
    makes the interruption budget deterministic.

    The navigation deadline is a separate clock, and pinning the other two does
    *not* reach it. ``candidate_next_question_navigation`` resolves
    ``clock = now_fn or _utc_now`` from its own module global and passes it
    explicitly to ``validate_invitation_token`` as ``now_fn``, and an explicit
    ``now_fn`` overrides the callee's module default. The deadline comparison
    therefore runs on whatever ``candidate_next_question_navigation._utc_now``
    returns, so that is the attribute pinned here. Without it the deadline tests
    would be wall-clock dependent: they would pass only while the real date
    happened to sit on the right side of the seeded deadline.
    """

    from app.database import connection
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db

    override = app.dependency_overrides[get_db]
    yielded = override()
    assert yielded is db
    assert yielded.get_bind() is isolated_database
    assert yielded.get_bind().url.get_backend_name() == "sqlite"
    assert yielded.get_bind() is not connection.engine
    assert connection.SessionLocal.kw["bind"] is connection.engine

    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(interruption_service, "_utc_now", lambda: NOW)
    # The clock the navigation service actually reads. ``monkeypatch`` restores
    # all three on teardown, so no explicit cleanup is needed here.
    monkeypatch.setattr(navigation_service, "_utc_now", lambda: NOW)
    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class Seeded:
    """The rows one test owns, plus the raw token it may present."""

    def __init__(self, exam, candidate, invitation, attempt, questions, token):
        self.exam = exam
        self.candidate = candidate
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.token = token


def seed(
    db,
    *,
    question_count=3,
    attempt_status=AttemptStatus.IN_PROGRESS,
    position=1,
    started_at="default",
    deadline_at="default",
    invitation_status=InvitationStatus.PENDING,
    expires_at="default",
    exam_status=ExamStatus.PUBLISHED,
):
    """One published exam, one invitation, one attempt, and a persisted order.

    The attempt is created and then activated the way Issue #120/#126 activate
    it: ``started_at`` and ``deadline_at`` set together with
    ``current_question_position`` in one flush. ``position`` is written straight
    to the column so a test can seed a value the startup flow would never write
    without going through a service that refuses it.

    ``started_at``, ``deadline_at`` and ``expires_at`` accept the sentinel
    ``"default"`` so a test can pass ``None`` explicitly to build a corrupt
    running row, or a real past instant to build a genuinely expired link.
    """

    suffix = generate_invitation_token()[:12]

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
        name=f"Next Question API {suffix}",
        status=exam_status,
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

    raw_token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=invitation_status,
        created_at=NOW - 2 * DAY,
        expires_at=NOW + DAY if expires_at == "default" else expires_at,
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()

    questions = []
    for index in range(question_count):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10 + index,
            image_reference=(
                f"images/question-{index + 1}.png" if index % 2 == 0 else None
            ),
        )
        db.add(question)
        db.flush()
        # Non-contiguous option positions (10, 20, 30) so an ordering assertion
        # cannot pass by falling back to insertion order or id order.
        for option_position in (10, 20, 30):
            db.add(
                ExamQuestionOption(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    text=f"Option {option_position} of question {index + 1}",
                    position=option_position,
                    is_correct=option_position == 10,
                )
            )
        questions.append(question)
    db.flush()

    resolved_started_at = (
        NOW - timedelta(minutes=5) if started_at == "default" else started_at
    )
    resolved_deadline_at = NOW + DAY if deadline_at == "default" else deadline_at

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=attempt_status,
        started_at=resolved_started_at,
        deadline_at=resolved_deadline_at,
        current_question_position=position,
        active_session_id_hash=hash_session_id(TEST_SESSION_ID),
        session_generation=1,
    )
    db.add(attempt)
    db.flush()

    # The real Issue #123 service builds the order, so the positions under test
    # are produced by the same code that produces them in production.
    ensure_question_order(db, attempt.id)
    db.commit()

    return Seeded(exam, candidate, invitation, attempt, questions, raw_token)


# ---------------------------------------------------------------------------
# Request helpers and readers
# ---------------------------------------------------------------------------


def post(client, token, **extra):
    return client.post(ENDPOINT, json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1, **extra})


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


def persisted_position(db, attempt_id):
    return db.scalar(
        select(AssessmentAttempt.current_question_position)
        .where(AssessmentAttempt.id == attempt_id)
        .execution_options(populate_existing=True)
    )


def persisted_status(db, attempt_id):
    return db.scalar(
        select(AssessmentAttempt.status)
        .where(AssessmentAttempt.id == attempt_id)
        .execution_options(populate_existing=True)
    )


def question_id_at(db, attempt_id, position):
    return db.scalar(
        select(AttemptQuestionOrder.exam_question_id).where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.position == position,
        )
    )


def ordered_question_ids(db, attempt_id):
    return [
        row.exam_question_id
        for row in db.execute(
            select(AttemptQuestionOrder.exam_question_id)
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        ).all()
    ]


def option_ids_at(db, exam_question_id):
    return [
        row.id
        for row in db.execute(
            select(ExamQuestionOption.id)
            .where(ExamQuestionOption.exam_question_id == exam_question_id)
            .order_by(ExamQuestionOption.position)
        ).all()
    ]


def store_answer(db, attempt, exam_question_id, selected_option_id):
    """Persist one answer row directly, as Issue #128 would."""

    answer = CandidateAnswer(
        attempt_id=attempt.id,
        exam_question_id=exam_question_id,
        selected_option_id=selected_option_id,
        submitted_at=NOW - timedelta(minutes=2),
    )
    db.add(answer)
    db.commit()
    return answer


def stored_answers(db, attempt_id):
    return [
        (row.exam_question_id, row.selected_option_id, row.submitted_at)
        for row in db.execute(
            select(
                CandidateAnswer.exam_question_id,
                CandidateAnswer.selected_option_id,
                CandidateAnswer.submitted_at,
            )
            .where(CandidateAnswer.attempt_id == attempt_id)
            .order_by(CandidateAnswer.exam_question_id)
            .execution_options(populate_existing=True)
        ).all()
    ]


def attempt_snapshot(db, attempt_id):
    """Every attempt field a navigation must leave untouched except position."""

    attempt = db.get(AssessmentAttempt, attempt_id, populate_existing=True)
    return {
        "status": attempt.status,
        "started_at": attempt.started_at,
        "deadline_at": attempt.deadline_at,
        "completed_at": attempt.completed_at,
        "official_score": attempt.official_score,
        "max_score": attempt.max_score,
        "hr_decision": attempt.hr_decision,
        "exam_id": attempt.exam_id,
        "candidate_id": attempt.candidate_id,
        "exam_invitation_id": attempt.exam_invitation_id,
    }


def attempt_event_count(db, attempt_id):
    return len(
        db.execute(
            select(AttemptEvent.id).where(AttemptEvent.attempt_id == attempt_id)
        ).all()
    )



# ---------------------------------------------------------------------------
# 1. Successful navigation
# ---------------------------------------------------------------------------


def test_advances_by_exactly_one_position(client, db):
    world = seed(db, position=1)

    response = post(client, world.token)

    assert response.status_code == 200
    assert response.json()["position"] == 2
    assert persisted_position(db, world.attempt.id) == 2


def test_returns_the_question_at_the_new_position_not_the_old_one(client, db):
    world = seed(db, position=1)
    first_question_id = question_id_at(db, world.attempt.id, 1)
    second_question_id = question_id_at(db, world.attempt.id, 2)

    response = post(client, world.token)

    body = response.json()
    assert body["question"]["id"] == second_question_id
    assert body["question"]["id"] != first_question_id
    assert body["question"]["position"] == 2


def test_the_question_text_matches_the_snapshot_at_the_new_position(client, db):
    world = seed(db, position=1)
    second_question_id = question_id_at(db, world.attempt.id, 2)
    expected_text = db.scalar(
        select(ExamQuestion.text).where(ExamQuestion.id == second_question_id)
    )

    body = post(client, world.token).json()

    assert body["question"]["question_text"] == expected_text


def test_is_final_is_false_before_the_last_question(client, db):
    world = seed(db, position=1, question_count=3)

    body = post(client, world.token).json()

    assert body["position"] == 2
    assert body["is_final"] is False


def test_is_final_is_true_on_the_last_question(client, db):
    world = seed(db, position=2, question_count=3)

    body = post(client, world.token).json()

    assert body["position"] == 3
    assert body["is_final"] is True


def test_a_single_question_exam_is_final_immediately(client, db):
    world = seed(db, position=1, question_count=1)

    response = post(client, world.token)

    # Position 1 is already the last position, so there is nowhere to advance.
    assert response.status_code == 409
    assert persisted_position(db, world.attempt.id) == 1


def test_navigation_changes_no_attempt_field_but_the_position(client, db):
    world = seed(db, position=1)
    before = attempt_snapshot(db, world.attempt.id)

    post(client, world.token)

    assert attempt_snapshot(db, world.attempt.id) == before
    assert persisted_position(db, world.attempt.id) == 2


def test_navigation_writes_no_attempt_event(client, db):
    world = seed(db, position=1)
    before = attempt_event_count(db, world.attempt.id)

    post(client, world.token)

    assert attempt_event_count(db, world.attempt.id) == before


def test_navigation_creates_no_attempt(client, db):
    world = seed(db, position=1)
    before = len(db.execute(select(AssessmentAttempt.id)).all())

    post(client, world.token)

    assert len(db.execute(select(AssessmentAttempt.id)).all()) == before


# ---------------------------------------------------------------------------
# 2. Persisted order and option ordering
# ---------------------------------------------------------------------------


def test_the_persisted_randomized_order_is_respected(client, db):
    world = seed(db, position=1, question_count=3)
    order = ordered_question_ids(db, world.attempt.id)

    body = post(client, world.token).json()

    # The returned question is whatever the persisted order puts at position 2,
    # whatever the shuffle produced, and not simply the second inserted row.
    assert body["question"]["id"] == order[1]
    assert body["position"] == 2


def test_options_arrive_in_ascending_stored_position(client, db):
    world = seed(db, position=1)
    second_question_id = question_id_at(db, world.attempt.id, 2)
    expected = option_ids_at(db, second_question_id)

    body = post(client, world.token).json()

    assert [option["id"] for option in body["question"]["options"]] == expected
    assert [option["position"] for option in body["question"]["options"]] == [
        10,
        20,
        30,
    ]


def test_navigation_does_not_change_the_persisted_order(client, db):
    world = seed(db, position=1)
    before = ordered_question_ids(db, world.attempt.id)

    post(client, world.token)

    assert ordered_question_ids(db, world.attempt.id) == before


# ---------------------------------------------------------------------------
# 3. Unanswered current question, and preserved answers
# ---------------------------------------------------------------------------


def test_an_unanswered_current_question_does_not_prevent_navigation(client, db):
    world = seed(db, position=1)
    assert stored_answers(db, world.attempt.id) == []

    response = post(client, world.token)

    assert response.status_code == 200
    assert persisted_position(db, world.attempt.id) == 2


def test_an_existing_answer_is_left_exactly_as_it_was(client, db):
    world = seed(db, position=1)
    first_question_id = question_id_at(db, world.attempt.id, 1)
    option_id = option_ids_at(db, first_question_id)[0]
    store_answer(db, world.attempt, first_question_id, option_id)
    before = stored_answers(db, world.attempt.id)

    post(client, world.token)

    assert stored_answers(db, world.attempt.id) == before


def test_navigation_creates_no_answer_row(client, db):
    world = seed(db, position=1)

    post(client, world.token)

    assert stored_answers(db, world.attempt.id) == []


def test_an_answer_on_a_later_question_survives_navigation(client, db):
    world = seed(db, position=1)
    third_question_id = question_id_at(db, world.attempt.id, 3)
    option_id = option_ids_at(db, third_question_id)[0]
    store_answer(db, world.attempt, third_question_id, option_id)
    before = stored_answers(db, world.attempt.id)

    post(client, world.token)

    assert stored_answers(db, world.attempt.id) == before


# ---------------------------------------------------------------------------
# 4. Final-question behaviour
# ---------------------------------------------------------------------------


def test_the_final_question_is_refused_with_409(client, db):
    world = seed(db, position=3, question_count=3)

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL


def test_the_final_question_does_not_move_the_position(client, db):
    world = seed(db, position=3, question_count=3)

    post(client, world.token)

    assert persisted_position(db, world.attempt.id) == 3


def test_the_final_question_does_not_submit_the_attempt(client, db):
    world = seed(db, position=3, question_count=3)

    post(client, world.token)

    assert persisted_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_the_final_question_does_not_close_the_attempt(client, db):
    world = seed(db, position=3, question_count=3)

    post(client, world.token)

    attempt = db.get(AssessmentAttempt, world.attempt.id, populate_existing=True)
    assert attempt.completed_at is None
    assert attempt.status is AttemptStatus.IN_PROGRESS


def test_the_final_question_writes_no_attempt_event(client, db):
    world = seed(db, position=3, question_count=3)
    before = attempt_event_count(db, world.attempt.id)

    post(client, world.token)

    assert attempt_event_count(db, world.attempt.id) == before


def test_repeated_requests_at_the_final_question_stay_refused(client, db):
    world = seed(db, position=3, question_count=3)

    for _ in range(3):
        assert post(client, world.token).status_code == 409

    assert persisted_position(db, world.attempt.id) == 3
    assert persisted_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 5. One-way navigation, and no previous-question capability
# ---------------------------------------------------------------------------


def test_no_request_moves_the_position_backwards(client, db):
    world = seed(db, position=2, question_count=3)

    post(client, world.token)
    assert persisted_position(db, world.attempt.id) == 3

    # At the end, every further request is refused and the position never drops.
    for _ in range(3):
        post(client, world.token)
        assert persisted_position(db, world.attempt.id) == 3


def test_the_module_exposes_no_previous_question_route(client):
    paths = {
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/v1/candidates")
    }

    assert "/api/v1/candidates/next-question" in paths
    assert not [path for path in paths if "previous" in path or "back" in path]


def test_the_endpoint_is_registered_once(client):
    matches = [
        route
        for route in app.routes
        if getattr(route, "path", "") == ENDPOINT
    ]

    assert len(matches) == 1
    assert "POST" in matches[0].methods


# ---------------------------------------------------------------------------
# 6. Authentication, malformed input, and client-supplied identity
# ---------------------------------------------------------------------------


def test_endpoint_requires_no_hr_authentication(client, db):
    world = seed(db, position=1)

    response = post(client, world.token)

    assert response.status_code == 200


@pytest.mark.parametrize("token", ["", "   ", "x", "not-a-real-token", "a" * 600])
def test_malformed_tokens_are_refused(client, db, token):
    seed(db, position=1)

    response = client.post(ENDPOINT, json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1})

    # A blank token is a 422 at the schema boundary; anything else that cannot
    # resolve is the same generic 409. Neither path may reveal why.
    assert response.status_code in (409, 422)


def test_an_unknown_token_is_refused_generically(client, db):
    seed(db, position=1)

    response = post(client, generate_invitation_token())

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL


def test_an_invalid_token_is_indistinguishable_from_an_ineligible_state(client, db):
    world = seed(db, position=1, attempt_status=AttemptStatus.SUBMITTED)

    invalid = post(client, generate_invitation_token())
    ineligible = post(client, world.token)

    assert invalid.status_code == ineligible.status_code == 409
    assert invalid.json() == ineligible.json()


@pytest.mark.parametrize(
    "extra",
    [
        {"position": 3},
        {"attempt_id": 1},
        {"candidate_id": 1},
        {"exam_id": 1},
        {"question_id": 1},
        {"is_final": True},
    ],
)
def test_a_client_supplied_field_is_rejected(client, db, extra):
    world = seed(db, position=1)

    response = post(client, world.token, **extra)

    assert response.status_code == 422
    assert persisted_position(db, world.attempt.id) == 1


def test_a_supplied_position_cannot_reach_the_navigation_service(client, db, monkeypatch):
    """Even bypassing the schema, the route has no position to pass on.

    The schema already blocks this at the HTTP boundary, so this test bypasses it
    and calls the route function directly with a ``position`` attribute set on the
    request object. It proves the handler reads the position from the attempt and
    never from the request, which is the guarantee that survives a future schema
    change.

    The request is built as the current contract's ``CandidateSessionRequest``,
    which is what the route actually accepts: the token plus the session
    ownership credentials. It carries the owning session, because the handler
    calls ``require_active_session`` before it navigates -- a request without
    valid credentials would be refused before the position was ever consulted,
    and the test would prove nothing about position handling.
    """

    world = seed(db, position=1)
    seen = {}

    from app.api.v1 import candidates as candidates_module

    real = candidates_module.navigate_to_next_question

    def spy(session, token, **kwargs):
        seen["kwargs"] = kwargs
        seen["token"] = token
        return real(session, token, **kwargs)

    monkeypatch.setattr(candidates_module, "navigate_to_next_question", spy)

    request = CandidateSessionRequest(
        token=world.token,
        session_id=TEST_SESSION_ID,
        session_generation=1,
    )
    # Smuggle a position onto the request object the schema would have rejected.
    object.__setattr__(request, "position", 3)

    result = candidates_module.navigate_to_next_question_endpoint(request, db)

    assert seen["kwargs"] == {}
    assert result.position == 2
    assert persisted_position(db, world.attempt.id) == 2


def test_malformed_bodies_are_rejected(client, db):
    seed(db, position=1)

    assert client.post(ENDPOINT, json={}).status_code == 422
    assert client.post(ENDPOINT, content=b"not json").status_code == 422


def test_whitespace_around_a_valid_token_is_tolerated(client, db):
    world = seed(db, position=1)

    response = client.post(ENDPOINT, json={"token": f"  {world.token}  ", "session_id": TEST_SESSION_ID, "session_generation": 1})

    assert response.status_code == 200


# ---------------------------------------------------------------------------
# 7. Lifecycle refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status_value",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_attempts_that_are_not_in_progress_are_refused(client, db, status_value):
    world = seed(db, position=1, attempt_status=status_value)

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert persisted_position(db, world.attempt.id) == 1
    assert persisted_status(db, world.attempt.id) is status_value


def test_an_in_progress_attempt_past_its_deadline_is_refused(client, db):
    world = seed(db, position=1, deadline_at=NOW - timedelta(minutes=1))

    response = post(client, world.token)

    assert response.status_code == 409
    assert persisted_position(db, world.attempt.id) == 1


def test_an_in_progress_attempt_without_a_clock_is_refused(client, db):
    world = seed(db, position=1, deadline_at=None)

    response = post(client, world.token)

    assert response.status_code == 409
    assert persisted_position(db, world.attempt.id) == 1


def test_a_cancelled_invitation_is_refused(client, db):
    world = seed(db, position=1, invitation_status=InvitationStatus.CANCELLED)

    assert post(client, world.token).status_code == 409


def test_a_cancelled_exam_is_refused(client, db):
    world = seed(db, position=1, exam_status=ExamStatus.CANCELLED)

    assert post(client, world.token).status_code == 409


def test_an_expired_invitation_is_refused(client, db):
    """An expired link is refused when the attempt has not started.

    Issue #85 deliberately lets a running attempt outlive its link window, so an
    ``In Progress`` row is governed by its own deadline instead. This test
    therefore uses a ``Not Started`` attempt, where the invitation's expiry is
    the rule that decides.
    """

    world = seed(
        db,
        position=1,
        attempt_status=AttemptStatus.NOT_STARTED,
        invitation_status=InvitationStatus.EXPIRED,
        expires_at=NOW - DAY,
    )

    assert post(client, world.token).status_code == 409


def test_a_running_attempt_outlives_its_link_window(client, db):
    """An In Progress attempt is governed by its own deadline, not the link."""

    world = seed(db, position=1, expires_at=NOW - DAY)

    # The invitation window has closed, but the attempt's own deadline is ahead.
    response = post(client, world.token)

    assert response.status_code == 200
    assert persisted_position(db, world.attempt.id) == 2


def test_an_attempt_that_does_not_exist_yet_is_refused(client, db):
    """An eligible invitation with no prepared attempt has nowhere to advance.

    The order rows are removed first: Issue #123's composite foreign keys make
    them depend on the attempt, so deleting the attempt while they exist would be
    refused by the database rather than by the route.
    """

    world = seed(db, position=1)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == world.attempt.id
        )
    )
    db.delete(world.attempt)
    db.commit()

    assert post(client, world.token).status_code == 409


# ---------------------------------------------------------------------------
# 8. Interruptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_an_active_interruption_refuses_navigation(client, db, source):
    world = seed(db, position=1)
    add_outage(db, world.attempt, source)

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert persisted_position(db, world.attempt.id) == 1


def test_an_open_internet_outage_does_not_refuse_navigation(client, db):
    """Issue #313: connectivity telemetry is not a timer pause."""

    world = seed(db, position=1)
    add_outage(db, world.attempt, "internet")

    response = post(client, world.token)

    assert response.status_code == 200
    assert persisted_position(db, world.attempt.id) == 2


@pytest.mark.parametrize("source", ["internet", "webcam", "screen"])
def test_a_recovered_interruption_permits_navigation(client, db, source):
    world = seed(db, position=1)
    add_outage(db, world.attempt, source, started_at=NOW - timedelta(seconds=30))
    close_outage(db, world.attempt, source, ended_at=NOW - timedelta(seconds=10))

    response = post(client, world.token)

    assert response.status_code == 200
    assert persisted_position(db, world.attempt.id) == 2


def test_overlapping_interruptions_block_until_all_are_recovered(client, db):
    world = seed(db, position=1)
    add_outage(db, world.attempt, "internet")
    add_outage(db, world.attempt, "webcam")
    add_outage(db, world.attempt, "screen")

    assert post(client, world.token).status_code == 409

    # Recovering one leaves the other two open, so navigation stays refused.
    close_outage(db, world.attempt, "internet", ended_at=NOW - timedelta(seconds=5))
    assert post(client, world.token).status_code == 409

    close_outage(db, world.attempt, "webcam", ended_at=NOW - timedelta(seconds=4))
    assert post(client, world.token).status_code == 409

    close_outage(db, world.attempt, "screen", ended_at=NOW - timedelta(seconds=3))
    response = post(client, world.token)

    assert response.status_code == 200
    assert persisted_position(db, world.attempt.id) == 2


def test_an_open_recording_interruption_is_refused(client, db):
    world = seed(db, position=1)
    # A webcam outage that is still open and never recovered. Navigation is
    # refused because a recording source is down, not because the budget is
    # exceeded: 60 seconds is well inside the 120-second allowance.
    add_outage(db, world.attempt, "webcam", started_at=NOW - timedelta(seconds=60))

    assert post(client, world.token).status_code == 409


def test_a_refused_interruption_leaves_answers_untouched(client, db):
    world = seed(db, position=1)
    first_question_id = question_id_at(db, world.attempt.id, 1)
    option_id = option_ids_at(db, first_question_id)[0]
    store_answer(db, world.attempt, first_question_id, option_id)
    before = stored_answers(db, world.attempt.id)
    add_outage(db, world.attempt, "screen")

    post(client, world.token)

    assert stored_answers(db, world.attempt.id) == before


# ---------------------------------------------------------------------------
# 9. Response privacy
# ---------------------------------------------------------------------------


def test_response_carries_only_the_approved_envelope(client, db):
    world = seed(db, position=1)

    body = post(client, world.token).json()

    assert set(body) == {"position", "is_final", "question"}
    assert set(body["question"]) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }
    assert all(
        set(option) == {"id", "option_text", "position"}
        for option in body["question"]["options"]
    )


def test_response_exposes_no_correctness_score_or_hr_metadata(client, db):
    world = seed(db, position=1)

    raw = post(client, world.token).text

    for forbidden in (
        "is_correct",
        "score",
        "answer_key",
        "correct",
        "exam_template",
        "created_by_hr",
        "attempt_id",
        "candidate_id",
        "invitation",
    ):
        assert forbidden not in raw


def test_response_never_contains_the_raw_token(client, db):
    world = seed(db, position=1)

    raw = post(client, world.token).text

    assert world.token not in raw


def test_response_carries_no_attempt_identifier(client, db):
    world = seed(db, position=1)

    body = post(client, world.token).json()

    assert str(world.attempt.id) not in {str(body["position"])}
    assert "attempt" not in body


# ---------------------------------------------------------------------------
# 10. Logging
# ---------------------------------------------------------------------------


def test_raw_token_never_appears_in_logs(client, db, caplog):
    world = seed(db, position=1)

    with caplog.at_level(logging.DEBUG):
        post(client, world.token)

    assert world.token not in caplog.text


def test_the_success_log_line_carries_no_credential(client, db, caplog):
    world = seed(db, position=1)

    with caplog.at_level(logging.INFO):
        post(client, world.token)

    lines = [
        record.getMessage()
        for record in caplog.records
        if "candidate_navigated_via_api" in record.getMessage()
    ]

    assert len(lines) == 1
    line = lines[0]
    assert world.token not in line
    assert str(world.attempt.id) in line
    assert "position=2" in line


def test_a_refused_request_logs_no_credential(client, db, caplog):
    world = seed(db, position=3, question_count=3)

    with caplog.at_level(logging.DEBUG):
        post(client, world.token)

    assert world.token not in caplog.text


# ---------------------------------------------------------------------------
# 11. Transaction ownership
# ---------------------------------------------------------------------------


def test_the_route_commits_exactly_once_on_success(client, db, monkeypatch):
    world = seed(db, position=1)
    calls = {"commit": 0, "rollback": 0}

    real_commit = Session.commit
    real_rollback = Session.rollback

    def counting_commit(self):
        calls["commit"] += 1
        return real_commit(self)

    def counting_rollback(self):
        calls["rollback"] += 1
        return real_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)

    response = post(client, world.token)

    assert response.status_code == 200
    assert calls["commit"] == 1
    assert calls["rollback"] == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"attempt_status": AttemptStatus.SUBMITTED},
        {"position": 3, "question_count": 3},
    ],
)
def test_a_refused_request_rolls_back_and_commits_nothing(
    client, db, monkeypatch, kwargs
):
    world = seed(db, **kwargs)
    calls = {"commit": 0, "rollback": 0}

    real_commit = Session.commit
    real_rollback = Session.rollback

    def counting_commit(self):
        calls["commit"] += 1
        return real_commit(self)

    def counting_rollback(self):
        calls["rollback"] += 1
        return real_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)

    response = post(client, world.token)

    assert response.status_code == 409
    assert calls["commit"] == 0
    assert calls["rollback"] >= 1


def test_a_failed_retrieval_rolls_back_the_advance(client, db, monkeypatch):
    """A retrieval failure must not leave the position advanced."""

    world = seed(db, position=1)
    from app.api.v1 import candidates as candidates_module

    def boom(*args, **kwargs):
        raise candidates_module.CandidateQuestionRetrievalError("simulated")

    monkeypatch.setattr(
        candidates_module, "get_candidate_current_question", boom
    )

    response = post(client, world.token)

    assert response.status_code == 409
    assert persisted_position(db, world.attempt.id) == 1


def test_a_database_error_maps_to_500_and_rolls_back(client, db, monkeypatch):
    world = seed(db, position=1)
    from app.api.v1 import candidates as candidates_module
    from sqlalchemy.exc import SQLAlchemyError as SAError

    def boom(*args, **kwargs):
        raise SAError("simulated")

    monkeypatch.setattr(candidates_module, "navigate_to_next_question", boom)

    response = post(client, world.token)

    assert response.status_code == 500
    assert response.json()["detail"] == FAILED_DETAIL
    assert persisted_position(db, world.attempt.id) == 1


def test_an_unexpected_error_propagates_and_rolls_back(client, db, monkeypatch):
    world = seed(db, position=1)
    from app.api.v1 import candidates as candidates_module

    def boom(*args, **kwargs):
        raise RuntimeError("simulated defect")

    monkeypatch.setattr(candidates_module, "navigate_to_next_question", boom)

    with pytest.raises(RuntimeError):
        post(client, world.token)

    assert persisted_position(db, world.attempt.id) == 1


# ---------------------------------------------------------------------------
# 12. Repeated and concurrent navigation
# ---------------------------------------------------------------------------


def test_a_sequential_retry_advances_again(client, db):
    """Navigation is not idempotent: each accepted request moves one step."""

    world = seed(db, position=1, question_count=3)

    first = post(client, world.token).json()
    second = post(client, world.token).json()

    assert first["position"] == 2
    assert second["position"] == 3
    assert persisted_position(db, world.attempt.id) == 3


def test_repeated_requests_cannot_skip_a_question(client, db):
    """No sequence of requests jumps over a position."""

    world = seed(db, position=1, question_count=3)
    seen = []

    for _ in range(4):
        response = post(client, world.token)
        if response.status_code == 200:
            seen.append(response.json()["position"])

    assert seen == [2, 3]
    assert persisted_position(db, world.attempt.id) == 3


def test_a_concurrent_navigation_refusal_maps_to_409_and_writes_nothing(
    client, db, monkeypatch
):
    """The route's *error mapping* for a lost race, not the race itself.

    ``ConcurrentNavigationError`` is raised here directly, so the navigation
    service never runs and no compare-and-swap is executed. What this proves is
    the route's contract for that outcome: a 409 with the generic detail, no
    commit, and no movement of the persisted position.

    It deliberately does not claim to prove Issue #130's compare-and-swap, nor
    PostgreSQL row-lock behaviour. SQLite treats ``SELECT ... FOR UPDATE`` as a
    no-op, so neither is reachable from this suite; the deterministic interleaving
    that proves the mechanism lives in
    ``test_candidate_next_question_navigation_service.py``.
    """

    world = seed(db, position=1, question_count=3)
    from app.api.v1 import candidates as candidates_module
    from app.services.candidate_next_question_navigation import (
        ConcurrentNavigationError,
    )

    def lost_race(*args, **kwargs):
        raise ConcurrentNavigationError("simulated lost race")

    monkeypatch.setattr(candidates_module, "navigate_to_next_question", lost_race)

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert persisted_position(db, world.attempt.id) == 1


def test_two_sequential_requests_never_produce_a_skipped_final_state(client, db):
    world = seed(db, position=1, question_count=2)

    first = post(client, world.token)
    second = post(client, world.token)

    assert first.status_code == 200
    assert first.json()["is_final"] is True
    assert second.status_code == 409
    assert persisted_position(db, world.attempt.id) == 2
    assert persisted_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 13. A corrupt persisted position, and an order that does not cover it
# ---------------------------------------------------------------------------


def test_a_null_current_position_is_refused(client, db):
    """An ``In Progress`` row with no persisted position has no "next".

    ``current_question_position`` is nullable, and the model's check constraint
    permits ``NULL``, so this is a representable corrupt row: it is what a row
    looks like if the attempt was activated without a position. Issue #130 refuses
    it rather than assuming position 1, because assuming would let a candidate
    skip a question the server never recorded as shown.
    """

    world = seed(db, position=None, question_count=3)

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert persisted_position(db, world.attempt.id) is None
    assert persisted_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_a_null_current_position_commits_nothing(client, db, monkeypatch):
    """The refusal is a rollback, not a silent repair of the position."""

    world = seed(db, position=None, question_count=3)
    calls = {"commit": 0, "rollback": 0}

    real_commit = Session.commit
    real_rollback = Session.rollback

    def counting_commit(self):
        calls["commit"] += 1
        return real_commit(self)

    def counting_rollback(self):
        calls["rollback"] += 1
        return real_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)

    response = post(client, world.token)

    assert response.status_code == 409
    assert calls["commit"] == 0
    assert calls["rollback"] == 1
    assert persisted_position(db, world.attempt.id) is None


def test_an_order_gap_at_the_current_position_is_refused(client, db):
    """A position the attempt's own order does not cover is refused, not skipped.

    The order is complete by construction, so a gap is a corrupt order. Issue #130
    refuses it rather than falling back to a neighbouring row, which is what keeps
    navigation from stepping off a position the attempt never assigned.
    """

    world = seed(db, position=2, question_count=3)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == world.attempt.id,
            AttemptQuestionOrder.position == 2,
        )
    )
    db.commit()

    response = post(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert persisted_position(db, world.attempt.id) == 2
    assert persisted_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_an_order_gap_at_the_current_position_commits_nothing(
    client, db, monkeypatch
):
    """A gap refusal writes nothing: the position stays where it was."""

    world = seed(db, position=2, question_count=3)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == world.attempt.id,
            AttemptQuestionOrder.position == 2,
        )
    )
    db.commit()

    calls = {"commit": 0, "rollback": 0}

    real_commit = Session.commit
    real_rollback = Session.rollback

    def counting_commit(self):
        calls["commit"] += 1
        return real_commit(self)

    def counting_rollback(self):
        calls["rollback"] += 1
        return real_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)

    response = post(client, world.token)

    assert response.status_code == 409
    assert calls["commit"] == 0
    assert calls["rollback"] == 1
    assert persisted_position(db, world.attempt.id) == 2
