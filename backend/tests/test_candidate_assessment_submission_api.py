"""Issue #134 API tests for the candidate assessment submission endpoint.

These are API-level tests: every case drives ``POST /api/v1/candidates/submission``
through ``TestClient`` and asserts on the HTTP response and on the database
afterwards, so the route's own input handling, its transaction ownership, and its
error mapping are what is under test, not Issue #133's submission logic (which
``test_candidate_assessment_submission_service.py`` already covers exhaustively).

What the suite is built to prove
--------------------------------
* The endpoint submits through Issue #133's service and adds no rule of its own.
  The attempt is seeded and its order built by the real Issue #123 service, so the
  snapshot the unanswered count is taken over is the one production writes.
* The route commits. A successful submission is visible to a *separate* session on
  the same engine, which a flush alone would not satisfy. Every refusal and every
  failure rolls back, so a rejected request leaves the attempt exactly as it was.
* A candidate cannot supply a target or a time. ``InvitationValidationRequest``
  forbids extra fields, so a smuggled ``attempt_id``, ``candidate_id``,
  ``exam_id``, ``status``, ``submitted_at``, ``completed_at``, ``official_score``,
  ``max_score``, or ``unanswered_question_count`` is a 422 that never reaches the
  handler.
* The refusals are uniform. An unknown or blank token, an invitation with no
  attempt, a ``Not Started`` attempt, a ``Timed Out``, ``Interrupted``, or
  ``Cancelled`` attempt, and an expired ``In Progress`` attempt all produce the
  same 409 with the same fixed detail, so the response cannot be used to learn
  whether an invitation, an attempt, or an exam exists.
* Nothing is disclosed. The response carries exactly ``status``, ``submitted_at``,
  and ``unanswered_question_count``: no identifier, no score, no answer key, no
  per-question detail. The raw token never reaches the log or an error body.
* Submitting preserves answers, order rows, and current position while scoring
  persists only the official score columns outside the candidate response.

Isolation
---------
Every test runs on its own in-memory SQLite database created from the real ORM
metadata. ``DATABASE_URL`` is required by ``app.core.config`` at import time, so
this module sets a syntactically valid but deliberately unreachable PostgreSQL
URL *before* anything imports the app. No PostgreSQL server is contacted, no
migration runs, and the developer database is never opened: SQLite ``sqlite://``
with ``StaticPool`` is a private in-process database.

That assignment is temporary, and it is undone at import time. Immediately after
the last ``app.*`` import, the module restores the variable exactly as it found
it: removed if it was absent, or written back to its previous value. Doing it
there rather than in a fixture is what makes it correct, because pytest imports
every test module during collection and runs fixtures only afterwards, so a
fixture would restore far too late to protect the modules collected next.

The clock is patched, not trusted. ``submit_candidate_assessment`` reads
``candidate_assessment_submission._utc_now`` and Issue #85's invitation validation
reads ``invitation_validation._utc_now``; both are pinned to ``NOW`` so the
deadline comparison and the stored ``completed_at`` are deterministic rather than
dependent on when the suite runs.
"""

import logging
import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. The host
# is loopback and the port is the discard port, so a stray connection attempt is
# refused immediately instead of reaching anything real.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue134:issue134@127.0.0.1:1/issue134_test_unused"
)

# The value this module found, so it can be put back. Importing this module has to
# set DATABASE_URL, because ``app.core.config`` reads it once at import time and
# raises when it is unset; there is no way to import the app without a value being
# present. What must not happen is the module *leaving* its own value behind.
#
# A plain assignment would do exactly that: ``os.environ`` is process-global and
# outlives this module, so every test module collected after this one would
# inherit ``issue134_test_unused``. The restore below the last ``app.*`` import
# puts the original value back before this module finishes importing, which is
# early enough to matter during collection.
#
# This matters for the two module families that read the variable at their own
# import time. The ``os.environ.setdefault`` modules keep whatever is already
# there, so a leaked value silently becomes their configuration instead of their
# inert ``sqlite:///:memory:`` placeholder. The PostgreSQL integration suites gate
# on their own ``ISSUE*_TEST_POSTGRES_URL`` variables and are unaffected either
# way, which is why restoring cannot change whether they run.
_ORIGINAL_DATABASE_URL = os.environ.get("DATABASE_URL")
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
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.services import candidate_assessment_submission as submission_service  # noqa: E402
from app.services import assessment_submission_scoring_orchestration as scoring_orchestration  # noqa: E402
from app.services import official_score_calculation as scoring_service  # noqa: E402
from app.services import candidate_next_question_navigation as navigation_service  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.candidate_reentry import hash_session_id  # noqa: E402
from app.services.recording_finalization import (  # noqa: E402
    InconsistentRecordingFinalizationStateError,
)

# The last ``app.*`` import is above, so the temporary value has done its job:
# ``app.core.config`` has read it and ``app.database.connection`` has built the
# global engine from it. Put the environment back *now*, at import time, rather
# than in a fixture.
#
# The timing is the whole point. Pytest imports every test module during
# collection and only runs fixtures afterwards, so a module-scoped fixture would
# restore far too late: every module collected after this one would import while
# ``issue134_test_unused`` was still in the environment. Restoring here means the
# next module to be collected sees the environment this module found.
#
# Nothing below needs the variable. The only remaining imports are inside
# fixtures and test bodies, and they are all of modules already imported above
# (``app.database.connection``, ``app.api.v1.candidates``, ``fastapi.testclient``),
# so they resolve from ``sys.modules`` without re-reading the environment.
if _ORIGINAL_DATABASE_URL is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _ORIGINAL_DATABASE_URL

ENDPOINT = "/api/v1/candidates/submission"
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"
NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
BASE = NOW - timedelta(minutes=10)
DAY = timedelta(days=1)

# The generic refusals the route returns. Pinned as literals so a change to the
# wording is a deliberate edit to this suite rather than a silent drift.
NOT_ALLOWED_DETAIL = "Assessment cannot be submitted for this invitation"
SUBMISSION_FAILED_DETAIL = "Assessment submission could not be completed"

# Every field the successful response is allowed to carry. Anything else is a
# disclosure the PRD forbids, so the set is asserted exactly rather than sampled.
ALLOWED_RESPONSE_FIELDS = {
    "status",
    "submitted_at",
    "unanswered_question_count",
}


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
    # clock is the one that must be pinned; Issue #85's invitation validation has
    # its own, and an unpinned one would make the deadline depend on wall time.
    #
    # The next-question route is exercised too, by the two tests that prove
    # reaching the final question never submits. That path reads two further
    # clocks: Issue #130's navigation service, which resolves the attempt through
    # its own ``validate_invitation_token`` call, and Issue #140's interruption
    # read. Leaving either unpinned makes those tests depend on whether the suite
    # happened to run before the seeded deadline, which is a wall-clock race and
    # not a property of the code under test.
    monkeypatch.setattr(submission_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(scoring_orchestration, "_utc_now", lambda: NOW)
    monkeypatch.setattr(navigation_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(interruption_service, "_utc_now", lambda: NOW)

    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class World:
    """Everything one seeded attempt needs, so a test can aim at any part."""

    def __init__(
        self, candidate, exam, invitation, attempt, questions, options, token
    ):
        self.candidate = candidate
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.options = options
        self.token = token

    def option(self, question_index, option_index=1):
        """An option of the question at the given *seed* index."""

        return self.options[self.questions[question_index].id][option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    question_count=3,
    options_per_question=3,
    token=None,
    started_at=BASE,
    deadline_at=NOW + timedelta(minutes=20),
    expires_at=NOW + DAY,
    completed_at=None,
    create_attempt=True,
    exam_name="Issue 134 exam",
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    The order is built by the real Issue #123 service, so the snapshot the
    unanswered count is taken over is produced by the same code that produces it
    in production. ``position`` is written straight to the column so a test can
    seed a value the startup flow would never write without going through a
    service that refuses it.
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
                exam_question_id=question.id,
                exam_invitation_id=invitation.id,
                text=f"Option {option_index + 1} of question {index + 1}",
                position=option_index + 1,
                is_correct=option_index == 0,
            )
            db.add(option)
            question_options.append(option)
        db.flush()
        options[question.id] = question_options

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
            active_session_id_hash=hash_session_id(TEST_SESSION_ID),
            session_generation=1,
        )
        db.add(attempt)
        db.flush()

    if attempt is not None:
        ensure_question_order(db, attempt.id)
    db.commit()

    return World(candidate, exam, invitation, attempt, questions, options, raw_token)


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


# ---------------------------------------------------------------------------
# Request helpers
# ---------------------------------------------------------------------------


def post_submission(client, token):
    return client.post(ENDPOINT, json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1})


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
# 1. Successful submission and persisted state
# ---------------------------------------------------------------------------


def test_a_successful_submission_returns_the_approved_response(client, db):
    world = seed_world(db)
    for index in range(3):
        answer(db, world, index)

    response = post_submission(client, world.token)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == AttemptStatus.SUBMITTED.value
    assert body["unanswered_question_count"] == 0


def test_a_successful_submission_persists_the_status(client, db):
    world = seed_world(db)

    assert post_submission(client, world.token).status_code == 200

    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED


def test_a_successful_submission_is_committed_and_visible_to_another_session(
    client, db, isolated_database
):
    """The route owns the commit, so a flush alone would fail this test."""

    world = seed_world(db)

    assert post_submission(client, world.token).status_code == 200

    with Session(isolated_database) as fresh:
        status = fresh.execute(
            select(AssessmentAttempt.status).where(
                AssessmentAttempt.id == world.attempt.id
            )
        ).scalar_one()
        completed_at = fresh.execute(
            select(AssessmentAttempt.completed_at).where(
                AssessmentAttempt.id == world.attempt.id
            )
        ).scalar_one()

    assert status is AttemptStatus.SUBMITTED
    assert completed_at is not None


def test_unanswered_questions_are_counted_and_do_not_block(client, db):
    world = seed_world(db)
    answer(db, world, 0)

    response = post_submission(client, world.token)

    assert response.status_code == 200
    assert response.json()["unanswered_question_count"] == 2


def test_a_cleared_answer_counts_as_unanswered(client, db):
    world = seed_world(db, question_count=2)
    answer(db, world, 0)
    answer(db, world, 1, cleared=True)

    response = post_submission(client, world.token)

    assert response.status_code == 200
    assert response.json()["unanswered_question_count"] == 1


def test_submitting_from_an_early_question_counts_all_remaining(client, db):
    """FR-22: submission is possible from any question, not only the last."""

    world = seed_world(db, position=1, question_count=5)
    answer(db, world, 0)

    response = post_submission(client, world.token)

    assert response.status_code == 200
    assert response.json()["unanswered_question_count"] == 4


# ---------------------------------------------------------------------------
# 2. Server-generated timezone-aware timestamp
# ---------------------------------------------------------------------------


def test_the_submission_instant_is_the_server_clock(client, db):
    world = seed_world(db)

    response = post_submission(client, world.token)

    body = response.json()
    assert body["submitted_at"] is not None
    assert stored_completed_at(db, world.attempt.id) == NOW


def test_the_submission_instant_is_timezone_aware(client, db):
    world = seed_world(db)

    response = post_submission(client, world.token)

    parsed = datetime.fromisoformat(response.json()["submitted_at"])
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() is not None
    assert parsed.utcoffset() == timedelta(0)


def test_a_candidate_cannot_supply_the_submission_instant(client, db):
    """A smuggled ``submitted_at`` is a 422 and never reaches the handler."""

    world = seed_world(db)

    response = client.post(
        ENDPOINT,
        json={"token": world.token, "session_id": TEST_SESSION_ID, "session_generation": 1, "submitted_at": "2020-01-01T00:00:00+00:00"},
    )

    assert response.status_code == 422
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


# ---------------------------------------------------------------------------
# 3. Invalid invitation tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("token", ["not-the-token", "a" * 500])
def test_an_unusable_token_is_refused(client, db, token):
    world = seed_world(db)

    response = post_submission(client, token)

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_ALLOWED_DETAIL
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


@pytest.mark.parametrize("token", ["", "   "])
def test_a_blank_token_is_a_validation_error(client, db, token):
    """A blank token is malformed input, refused by the envelope's own validator."""

    world = seed_world(db)

    response = post_submission(client, token)

    assert response.status_code == 422
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_a_missing_token_is_a_validation_error(client, db):
    seed_world(db)

    response = client.post(ENDPOINT, json={})

    assert response.status_code == 422


def test_an_invitation_without_an_attempt_is_refused(client, db):
    world = seed_world(db, create_attempt=False)

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_ALLOWED_DETAIL


# ---------------------------------------------------------------------------
# 4. Not Started and other ineligible / terminal states
# ---------------------------------------------------------------------------


def test_a_not_started_attempt_is_refused(client, db):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_ALLOWED_DETAIL
    assert stored_status(db, world.attempt.id) is AttemptStatus.NOT_STARTED
    assert stored_completed_at(db, world.attempt.id) is None


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED],
)
def test_another_terminal_status_is_not_reported_as_a_submission(client, db, status):
    world = seed_world(db, status=status)

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_ALLOWED_DETAIL
    assert stored_status(db, world.attempt.id) is status


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED],
)
def test_another_terminal_status_keeps_its_own_completion_instant(client, db, status):
    original = NOW - timedelta(minutes=5)
    world = seed_world(db, status=status, completed_at=original)

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert stored_completed_at(db, world.attempt.id) == original


# ---------------------------------------------------------------------------
# 5. Expired attempt
# ---------------------------------------------------------------------------


def test_an_expired_in_progress_attempt_is_refused(client, db):
    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert response.json()["detail"] == NOT_ALLOWED_DETAIL


def test_an_expired_attempt_is_not_turned_into_timed_out(client, db):
    """Timeout processing belongs to its own issue; submission must not write it."""

    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    post_submission(client, world.token)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


# ---------------------------------------------------------------------------
# 6. Repeated submission preserves the original timestamp
# ---------------------------------------------------------------------------


def test_a_repeated_submission_returns_the_original_instant(client, db):
    world = seed_world(db)
    answer(db, world, 0)

    first = post_submission(client, world.token)
    second = post_submission(client, world.token)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["submitted_at"] == first.json()["submitted_at"]


def test_a_repeated_submission_does_not_move_the_stored_instant(client, db):
    world = seed_world(db)

    first = post_submission(client, world.token)
    original = stored_completed_at(db, world.attempt.id)

    post_submission(client, world.token)

    assert stored_completed_at(db, world.attempt.id) == original
    assert datetime.fromisoformat(first.json()["submitted_at"]) == original


def test_a_repeated_submission_reports_the_same_unanswered_count(client, db):
    world = seed_world(db)
    answer(db, world, 0)

    first = post_submission(client, world.token)
    second = post_submission(client, world.token)

    assert (
        second.json()["unanswered_question_count"]
        == first.json()["unanswered_question_count"]
        == 2
    )


# ---------------------------------------------------------------------------
# 7. No arbitrary attempt id or candidate-controlled timestamp
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value",
    [
        ("attempt_id", 1),
        ("candidate_id", 1),
        ("exam_id", 1),
        ("exam_invitation_id", 1),
        ("status", "Submitted"),
        ("completed_at", "2020-01-01T00:00:00+00:00"),
        ("official_score", 100),
        ("max_score", 100),
        ("unanswered_question_count", 0),
        ("hr_decision", "Passed"),
    ],
)
def test_a_smuggled_field_is_a_validation_error(client, db, field, value):
    world = seed_world(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": world.token,
            "session_id": TEST_SESSION_ID,
            "session_generation": 1,
            field: value,
        },
    )

    assert response.status_code == 422
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


def test_the_attempt_is_resolved_from_the_token_not_the_body(client, db):
    """Two attempts, one token: only the token's own attempt is submitted."""

    first = seed_world(db, exam_name="First exam")
    second = seed_world(db, exam_name="Second exam")

    response = post_submission(client, first.token)

    assert response.status_code == 200
    assert stored_status(db, first.attempt.id) is AttemptStatus.SUBMITTED
    assert stored_status(db, second.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 8. Exact response-field allowlist
# ---------------------------------------------------------------------------


def test_the_response_carries_only_the_approved_fields(client, db):
    world = seed_world(db)

    body = post_submission(client, world.token).json()

    assert set(body) == ALLOWED_RESPONSE_FIELDS


@pytest.mark.parametrize(
    "forbidden",
    [
        "official_score",
        "max_score",
        "score",
        "is_correct",
        "answer_key",
        "attempt_id",
        "candidate_id",
        "exam_id",
        "exam_invitation_id",
        "token",
        "questions",
        "answers",
        "hr_decision",
    ],
)
def test_the_response_never_carries_a_forbidden_field(client, db, forbidden):
    world = seed_world(db)

    body = post_submission(client, world.token).json()

    assert forbidden not in body


def test_the_response_does_not_echo_the_token(client, db):
    world = seed_world(db)

    response = post_submission(client, world.token)

    assert world.token not in response.text


# ---------------------------------------------------------------------------
# 9. Previously saved answers remain unchanged
# ---------------------------------------------------------------------------


def test_saved_answers_survive_submission(client, db):
    world = seed_world(db)
    first = answer(db, world, 0, option_index=1)
    second = answer(db, world, 1, option_index=2)
    third = answer(db, world, 2, cleared=True)

    expected = {
        first.id: first.selected_option_id,
        second.id: second.selected_option_id,
        third.id: None,
    }

    assert post_submission(client, world.token).status_code == 200

    rows = stored_answers(db, world.attempt.id)
    assert {row.id: row.selected_option_id for row in rows} == expected


def test_submission_does_not_touch_the_answer_timestamp(client, db):
    world = seed_world(db, question_count=2)
    answer(db, world, 0)
    answer(db, world, 1)
    before = [row.submitted_at for row in stored_answers(db, world.attempt.id)]

    post_submission(client, world.token)

    after = [row.submitted_at for row in stored_answers(db, world.attempt.id)]
    assert after == before


def test_the_question_order_snapshot_is_unchanged(client, db):
    world = seed_world(db)
    before = [
        (row.id, row.exam_question_id, row.position)
        for row in stored_order(db, world.attempt.id)
    ]

    post_submission(client, world.token)

    after = [
        (row.id, row.exam_question_id, row.position)
        for row in stored_order(db, world.attempt.id)
    ]
    assert after == before


def test_the_current_position_is_not_advanced(client, db):
    world = seed_world(db, position=2)

    post_submission(client, world.token)

    position = db.execute(
        select(AssessmentAttempt.current_question_position).where(
            AssessmentAttempt.id == world.attempt.id
        )
    ).scalar_one()
    assert position == 2


def test_submission_scores_and_persists_result_without_disclosing_it(client, db):
    world = seed_world(db)
    answer(db, world, 0)

    response = post_submission(client, world.token)

    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == world.attempt.id
        )
    ).one()
    assert str(row.official_score) == "0.00"
    assert str(row.max_score) == "33.00"
    assert "official_score" not in response.json()
    assert "max_score" not in response.json()


def test_submission_retry_recovers_a_failed_score_calculation(
    client, db, monkeypatch
):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    def fail_scoring(*args, **kwargs):
        raise scoring_service.AttemptNotScorableError("injected scoring failure")

    monkeypatch.setattr(scoring_orchestration, "calculate_official_score", fail_scoring)
    failed = post_submission(client, world.token)

    assert failed.status_code == 500
    assert stored_status(db, world.attempt.id) is AttemptStatus.SUBMITTED
    assert stored_completed_at(db, world.attempt.id) == NOW
    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == world.attempt.id
        )
    ).one()
    assert row.official_score is None
    assert row.max_score is None

    monkeypatch.setattr(
        scoring_orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )
    retried = post_submission(client, world.token)

    assert retried.status_code == 200
    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == world.attempt.id
        )
    ).one()
    assert str(row.official_score) == "10.00"
    assert str(row.max_score) == "33.00"


# ---------------------------------------------------------------------------
# 10. Raw token absent from logs and error responses
# ---------------------------------------------------------------------------


def test_the_raw_token_is_not_logged_on_success(client, db, caplog):
    world = seed_world(db)

    with caplog.at_level(logging.DEBUG):
        post_submission(client, world.token)

    text = "\n".join(record.getMessage() for record in caplog.records)

    assert world.token not in text
    assert "candidate_assessment_submitted_via_api" in text


def test_the_raw_token_is_not_logged_on_refusal(client, db, caplog):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    with caplog.at_level(logging.DEBUG):
        post_submission(client, world.token)

    text = "\n".join(record.getMessage() for record in caplog.records)

    assert world.token not in text


def test_the_refusal_body_does_not_echo_the_token(client, db):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    response = post_submission(client, world.token)

    assert response.status_code == 409
    assert world.token not in response.text


def test_a_persistence_failure_does_not_echo_internals(client, db, monkeypatch):
    """A driver error is never echoed, and the session is rolled back."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError('relation "assessment_attempts" does not exist')

    monkeypatch.setattr(submission_service, "_lock_attempt", explode)

    response = post_submission(client, world.token)

    assert response.status_code == 500
    assert response.json()["detail"] == SUBMISSION_FAILED_DETAIL
    assert "assessment_attempts" not in response.text
    assert "relation" not in response.text
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# 10b. Blank input versus unusable input, and inconsistent state versus refusal
# ---------------------------------------------------------------------------


def test_a_blank_token_is_422_while_an_unusable_nonblank_token_is_409(client, db):
    """The two failure classes are different, and this pins the boundary.

    A blank or whitespace-only token is malformed input: the envelope's own
    non-blank validator refuses it, so FastAPI answers 422 and the handler never
    runs. An unusable but well-formed nonblank token reaches the service, which
    refuses it, and the route answers the generic 409. The endpoint docstrings
    claim exactly this, so the claim is asserted rather than described.
    """

    world = seed_world(db)

    for blank in ("", "   ", "\t"):
        blank_response = post_submission(client, blank)
        assert blank_response.status_code == 422

    unusable_response = post_submission(client, "not-the-token")
    assert unusable_response.status_code == 409
    assert unusable_response.json()["detail"] == NOT_ALLOWED_DETAIL

    # Neither class writes anything.
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_inconsistent_state_is_a_generic_500_not_a_refusal(client, db, monkeypatch):
    """A corrupt row is not a refusal, so it must not be reported as a 409.

    ``InconsistentSubmissionStateError`` means the stored rows contradict each
    other: the attempt does not belong to the resolved invitation, or it is
    ``Submitted`` with no completion instant. There is no correct answer to give
    the candidate and nothing they could do about it, so the route maps it to the
    same generic 500 a persistence failure produces, and the exception's own
    message never reaches the client.
    """

    world = seed_world(db)

    leaky = "attempt 1 does not belong to invitation 2"

    def explode(*args, **kwargs):
        raise submission_service.InconsistentSubmissionStateError(leaky)

    monkeypatch.setattr(submission_service, "_assert_association", explode)

    response = post_submission(client, world.token)

    assert response.status_code == 500
    assert response.status_code != 409
    assert response.json()["detail"] == SUBMISSION_FAILED_DETAIL
    assert response.json()["detail"] != NOT_ALLOWED_DETAIL
    assert leaky not in response.text
    assert "invitation 2" not in response.text

    # Rolled back, so the refusal left the attempt exactly as it was.
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_inconsistent_state_rolls_back_and_does_not_commit(client, db, monkeypatch):
    """The 500 path rolls back and never commits."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise submission_service.InconsistentSubmissionStateError("corrupt rows")

    monkeypatch.setattr(submission_service, "_assert_association", explode)

    commits = []
    rollbacks = []
    original_commit = db.commit
    original_rollback = db.rollback

    def counting_commit():
        commits.append(True)
        return original_commit()

    def counting_rollback():
        rollbacks.append(True)
        return original_rollback()

    monkeypatch.setattr(db, "commit", counting_commit)
    monkeypatch.setattr(db, "rollback", counting_rollback)

    assert post_submission(client, world.token).status_code == 500
    assert commits == []
    # The orchestration rolls back the service's failed submission unit, and the
    # route performs its own final cleanup before returning the generic error.
    assert len(rollbacks) == 2


def test_an_unexpected_exception_rolls_back_and_propagates_unchanged(
    client, db, monkeypatch
):
    """A non-SQLAlchemy, non-domain defect is not translated into an HTTP response.

    The route's last handler rolls back and re-raises. ``RuntimeError`` therefore
    reaches the server's own error handling rather than becoming a 409 or a 500,
    which is what ``pytest.raises`` proves: a translated exception would arrive as
    ``HTTPException`` instead. The rollback is counted, and the commit is not
    reached.
    """

    world = seed_world(db)

    marker = "unexpected-defect-marker"

    def explode(*args, **kwargs):
        raise RuntimeError(marker)

    monkeypatch.setattr(submission_service, "_assert_association", explode)

    commits = []
    rollbacks = []
    original_commit = db.commit
    original_rollback = db.rollback

    def counting_commit():
        commits.append(True)
        return original_commit()

    def counting_rollback():
        rollbacks.append(True)
        return original_rollback()

    monkeypatch.setattr(db, "commit", counting_commit)
    monkeypatch.setattr(db, "rollback", counting_rollback)

    # ``raise_server_exceptions=True`` is the default: the exception surfaces here
    # instead of being turned into a response, which is the propagation being
    # asserted.
    with pytest.raises(RuntimeError) as raised:
        post_submission(client, world.token)

    assert str(raised.value) == marker
    assert commits == []
    assert len(rollbacks) == 1
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_an_unexpected_exception_does_not_echo_internals_to_the_client(
    client, db, monkeypatch
):
    """Seen from the client, an unexpected defect is a bare 500 with no detail."""

    from fastapi.testclient import TestClient as _TestClient

    world = seed_world(db)

    marker = "unexpected-defect-marker"

    def explode(*args, **kwargs):
        raise RuntimeError(marker)

    monkeypatch.setattr(submission_service, "_assert_association", explode)

    with _TestClient(app, raise_server_exceptions=False) as lenient:
        response = lenient.post(ENDPOINT, json={"token": world.token, "session_id": TEST_SESSION_ID, "session_generation": 1})

    assert response.status_code == 500
    assert marker not in response.text
    assert world.token not in response.text


# ---------------------------------------------------------------------------
# 11. Route commits on success and rolls back on failures
# ---------------------------------------------------------------------------


def test_a_refused_submission_leaves_the_attempt_untouched(client, db):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    assert post_submission(client, world.token).status_code == 409

    assert stored_status(db, world.attempt.id) is AttemptStatus.NOT_STARTED
    assert stored_completed_at(db, world.attempt.id) is None


def test_a_failed_commit_is_a_generic_500(client, db, monkeypatch):
    """The commit itself can fail, and that path must roll back too."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError("could not serialize access")

    monkeypatch.setattr(db, "commit", explode)

    response = post_submission(client, world.token)

    assert response.status_code == 500
    assert response.json()["detail"] == SUBMISSION_FAILED_DETAIL
    assert "could not serialize" not in response.text


def test_the_orchestration_commits_submission_and_score_separately(
    client, db, monkeypatch
):
    """Submission and its score are committed in independent units of work."""

    world = seed_world(db)

    calls = []
    original = db.commit

    def counting_commit():
        calls.append(True)
        return original()

    monkeypatch.setattr(db, "commit", counting_commit)

    assert post_submission(client, world.token).status_code == 200
    assert len(calls) == 2


def test_the_route_does_not_commit_on_refusal(client, db, monkeypatch):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED)

    calls = []
    original = db.commit

    def counting_commit():
        calls.append(True)
        return original()

    monkeypatch.setattr(db, "commit", counting_commit)

    assert post_submission(client, world.token).status_code == 409
    assert calls == []


def test_submission_transaction_rolls_back_on_recording_finalization_failure(
    client, db
):
    world = seed_world(db)
    pending = RecordingMetadata(
        attempt_id=world.attempt.id,
        source="webcam",
        status=RecordingStatus.PENDING,
        started_at=BASE,
    )
    db.add(pending)
    db.commit()

    with pytest.raises(InconsistentRecordingFinalizationStateError):
        post_submission(client, world.token)

    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None
    assert db.get(RecordingMetadata, pending.id).status is RecordingStatus.PENDING


def test_reaching_the_final_question_does_not_submit(client, db, monkeypatch):
    """Reaching the last question must not submit the attempt (FR-07, FR-22)."""

    from app.api.v1 import candidates as candidates_route

    # One step away from the last question, so this request is the one that
    # arrives at it.
    world = seed_world(db, position=2, question_count=3)

    calls = []
    original = candidates_route.submit_and_score_assessment

    def counting_submit_and_score(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    # Observe the explicit-submit orchestration at the route boundary.
    monkeypatch.setattr(
        candidates_route, "submit_and_score_assessment", counting_submit_and_score
    )

    response = client.post(
        "/api/v1/candidates/next-question", json={"token": world.token, "session_id": TEST_SESSION_ID, "session_generation": 1}
    )

    assert response.status_code == 200
    assert response.json()["is_final"] is True
    assert calls == []
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, world.attempt.id) is None


def test_advancing_past_the_final_question_does_not_submit(client, db, monkeypatch):
    """The refusal at the end of the order submits nothing either."""

    from app.api.v1 import candidates as candidates_route

    world = seed_world(db, position=3, question_count=3)

    calls = []
    original = candidates_route.submit_and_score_assessment

    def counting_submit_and_score(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(
        candidates_route, "submit_and_score_assessment", counting_submit_and_score
    )

    response = client.post(
        "/api/v1/candidates/next-question", json={"token": world.token, "session_id": TEST_SESSION_ID, "session_generation": 1}
    )

    assert response.status_code == 409
    assert calls == []
    assert stored_status(db, world.attempt.id) is AttemptStatus.IN_PROGRESS
