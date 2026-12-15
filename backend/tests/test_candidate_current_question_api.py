"""Issue #125 API tests for the candidate current-question endpoint.

These are API-level tests: every case drives ``POST
/api/v1/candidates/current-question`` through ``TestClient`` and asserts on the
HTTP response, so the route's own resolution order, its lifecycle gate, and its
error mapping are what is under test, not Issue #124's read (which
``test_candidate_current_question_retrieval_service.py`` already covers).

What the suite is built to prove
--------------------------------
* The persisted ``AssessmentAttempt.current_question_position`` is the only
  authority for which question is returned. The attempt is seeded through the
  real Issue #123 ordering service and activated the way Issue #120/#126 do it,
  so the position under test is the one production writes.
* A candidate cannot supply a position. ``InvitationValidationRequest`` forbids
  extra fields, so ``{"token": ..., "position": 3}`` is a 422 and never reaches
  the handler. A separate test proves the same thing at the handler boundary by
  calling the route function directly with a position smuggled onto the request
  object, which the schema would have rejected.
* A missing, zero, or negative persisted position is refused. There is no
  fallback to position 1, and the test for a NULL position is deliberately
  paired with an assertion that position 1 *would* have returned a question, so
  a fallback implementation fails here instead of passing by accident.
* Retrieval mutates nothing: status, position, timestamps, the persisted order,
  and the attempt-event table are all compared before and after.
* The raw invitation token never reaches the log.

Isolation
---------
Every test runs on its own in-memory SQLite database created from the real ORM
metadata. ``DATABASE_URL`` is required by ``app.core.config`` at import time, so
this module sets a syntactically valid but deliberately unreachable PostgreSQL
URL *before* anything imports the app, and the ``isolated_database`` fixture
asserts that the configured engine is not the engine under test. No PostgreSQL
server is contacted, no migration runs, and the developer database is never
opened: SQLite ``sqlite://`` with ``StaticPool`` is a private in-process file.

The corrupt-position cases need a row the ORM's own CHECK constraint forbids.
SQLite enforces CHECK constraints, so those writes go through a raw connection
with ``PRAGMA ignore_check_constraints=ON``, exactly as the #124 suite disables
foreign keys to prove the service's guards rather than the schema's. The PRAGMA
is restored in a ``finally`` block.
"""

import logging
import os

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. This
# assignment exists so that import succeeds and so that the value is a
# deliberately unreachable one: the host is loopback and the port is the discard
# port, so a stray connection attempt is refused immediately instead of reaching
# anything real.
#
# This is a plain assignment, not ``setdefault``, so an inherited DATABASE_URL
# cannot win. What that buys is narrower than it looks: it fixes the value this
# module sets, not the value the application ends up configured with.
# ``app.database.connection`` builds its engine once, at import, from whatever
# DATABASE_URL was live at that moment. In a full-suite run another test module
# has usually imported that module first, so the global engine may well carry
# that module's URL rather than this one. Nothing here asserts anything about
# the global engine's URL or configuration, because such an assertion would
# depend on import order rather than on isolation.
#
# The isolation this suite relies on is enforced elsewhere, and it does not
# depend on the global engine at all: ``isolated_database`` creates a private
# in-memory SQLite engine, and ``client`` overrides the ``get_db`` dependency to
# yield a session bound to that engine. Every request in this module therefore
# runs on SQLite, whatever the global engine happens to point at.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue125:issue125@127.0.0.1:1/issue125_test_unused"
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
    AttemptStatus,
    Candidate,
    CandidateAnswer,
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
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.candidate_reentry import hash_session_id  # noqa: E402

ENDPOINT = "/api/v1/candidates/current-question"
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"
NOW = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# The generic refusal the route returns for every unavailable state. Pinned as a
# literal so a change to the wording is a deliberate edit to this suite.
UNAVAILABLE_DETAIL = "Current question is not available for this invitation"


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
    and they hold whatever else has been imported first:

    * the engine under test is SQLite;
    * it is in memory, with no file on disk;
    * it is a different object from the application's global engine.

    What is deliberately *not* asserted is anything about the global engine's
    URL, host, port, database name, or backend. ``app.database.connection``
    builds its engine once, at import, from whatever ``DATABASE_URL`` was live
    at that moment. In a full-suite run another test module has usually imported
    that module already, so the global engine carries the URL that was set when
    the first importer ran, not the one this module assigned. Asserting the
    global engine's URL here would therefore test import order rather than
    isolation, and would fail in CI, which exports its own ``DATABASE_URL``.

    The isolation that matters is that no request in this suite can reach that
    global engine at all, and that is proven by the ``client`` fixture: the
    ``get_db`` dependency is overridden to yield a session bound to this SQLite
    engine, so the application's session factory is never called.

    The global engine is only ever compared by identity here. It is never
    connected to, never queried, never reconfigured, and never disposed.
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

    # Deterministic server clock. No client-supplied timestamp is trusted, and
    # the deadline comparisons in Issue #85 must not depend on wall-clock time.
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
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
    (a NULL, a zero, a negative) without going through a service that refuses it.

    ``started_at``, ``deadline_at`` and ``expires_at`` accept the sentinel
    ``"default"`` so a test can pass ``None`` explicitly to build a corrupt
    running row, or a real past instant to build a genuinely expired link.

    ``expires_at`` is a parameter rather than a constant because the expiry
    boundary is decided by the timestamp, not by ``InvitationStatus.EXPIRED``.
    Issue #85 refuses a not-yet-started invitation when
    ``now >= invitation.expires_at``, so a test that wants an expired link must
    seed a past instant; setting the status alone leaves the timestamp in the
    future and the invitation still usable.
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
        name=f"Current Question API {suffix}",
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


def post(client, token, **extra):
    return client.post(ENDPOINT, json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1, **extra})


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


def attempt_snapshot(db, attempt_id):
    """Every field a retrieval must leave untouched."""

    db.expire_all()
    attempt = db.get(AssessmentAttempt, attempt_id)
    return (
        attempt.status,
        attempt.current_question_position,
        attempt.started_at,
        attempt.completed_at,
        attempt.deadline_at,
        attempt.official_score,
        attempt.max_score,
        attempt.hr_decision,
        attempt.hr_decided_by_id,
        attempt.hr_decision_updated_at,
    )


def corrupt_row(engine, db, statement, parameters):
    """Write a row the ORM's CHECK constraints forbid, then restore enforcement.

    SQLite enforces CHECK constraints, so a zero or negative
    ``current_question_position`` cannot be written through the ORM. The PRAGMA
    is connection-scoped and restored in ``finally``; the raw connection commits
    its own work so the session reads the corrupted value back from disk.

    ``db.expire_all()`` is not optional. The write happens on a different
    connection, so the session's identity map still holds the old value and
    SQLAlchemy would hand that stale instance to every later read, making a
    corrupt row look intact. Expiring forces the next read to hit the database,
    which is the state the test means to exercise.
    """

    raw = engine.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA ignore_check_constraints=ON")
        cursor.execute(statement, parameters)
        raw.commit()
        cursor.execute("PRAGMA ignore_check_constraints=OFF")
        raw.commit()
        cursor.close()
    finally:
        raw.close()
        db.expire_all()


def as_utc(value):
    """Normalize a stored timestamp for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it, so a
    naive value read back from the test database cannot be compared to an aware
    ``NOW`` without this. A naive stored value is interpreted as UTC, matching
    how the application writes it and how Issue #85's own ``_as_utc`` helper
    treats it.
    """

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def question_at(db, attempt_id, position):
    """The ``ExamQuestion`` row the persisted order puts at a position.

    Issue #123 randomizes the order, so a test may not assume which question
    lands at position 1. Assertions are made against this row instead.
    """

    db.expire_all()
    return db.get(ExamQuestion, question_id_at(db, attempt_id, position))


def position_of(db, attempt_id, exam_question_id):
    """The position the persisted order assigns to a question id."""

    db.expire_all()
    return db.scalar(
        select(AttemptQuestionOrder.position).where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.exam_question_id == exam_question_id,
        )
    )


# ---------------------------------------------------------------------------
# 1. Successful retrieval
# ---------------------------------------------------------------------------


def test_returns_the_persisted_current_question(client, db):
    """A valid token returns the question at the attempt's persisted position."""

    seeded = seed(db, position=1)
    expected = question_at(db, seeded.attempt.id, 1)

    response = post(client, seeded.token)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == expected.id
    assert body["position"] == 1
    assert body["question_text"] == expected.text
    assert body["image_reference"] == expected.image_reference
    assert body["selected_option_id"] is None


def test_returns_the_question_at_a_later_persisted_position(client, db):
    """The position is read from the row, not assumed to be the first one.

    This is the test that separates a real implementation from one that returns
    position 1 unconditionally: the attempt is seeded at position 3 and the
    response must be the question the persisted order puts there.
    """

    seeded = seed(db, question_count=4, position=3)

    response = post(client, seeded.token)

    assert response.status_code == 200
    body = response.json()
    assert body["position"] == 3
    assert body["id"] == question_id_at(db, seeded.attempt.id, 3)
    assert body["id"] != question_id_at(db, seeded.attempt.id, 1)


def test_options_arrive_in_ascending_stored_position(client, db):
    """Options keep their authored order and carry no correctness flag."""

    seeded = seed(db, position=1)
    expected = question_at(db, seeded.attempt.id, 1)

    body = post(client, seeded.token).json()

    assert [option["position"] for option in body["options"]] == [10, 20, 30]
    assert [option["option_text"] for option in body["options"]] == [
        f"Option 10 of question {expected.text.rsplit(' ', 1)[-1]}",
        f"Option 20 of question {expected.text.rsplit(' ', 1)[-1]}",
        f"Option 30 of question {expected.text.rsplit(' ', 1)[-1]}",
    ]
    for option in body["options"]:
        assert set(option) == {"id", "option_text", "position"}


def test_a_null_image_reference_is_returned_as_null(client, db):
    """The nullable branch of the mapping survives the endpoint.

    Issue #123 randomizes the order, so the test finds the one question seeded
    without an image reference and points the cursor at whatever position the
    persisted order gave it.
    """

    seeded = seed(db, question_count=3, position=1)
    imageless = next(
        question for question in seeded.questions if question.image_reference is None
    )
    target = position_of(db, seeded.attempt.id, imageless.id)
    assert target is not None

    seeded.attempt.current_question_position = target
    db.commit()

    body = post(client, seeded.token).json()

    assert body["position"] == target
    assert body["id"] == imageless.id
    assert body["image_reference"] is None


def test_endpoint_requires_no_hr_authentication(client, db):
    """The invitation token is the only credential; no header or session is sent."""

    seeded = seed(db, position=1)

    response = client.post(ENDPOINT, json={"token": seeded.token, "session_id": TEST_SESSION_ID, "session_generation": 1})

    assert response.status_code == 200
    assert "authorization" not in {key.lower() for key in response.request.headers}


def test_endpoint_is_registered_once(client, db):
    paths = [
        route.path for route in app.routes if getattr(route, "path", None) == ENDPOINT
    ]
    assert paths == [ENDPOINT]


# ---------------------------------------------------------------------------
# 2. Invalid invitations and ineligible states
# ---------------------------------------------------------------------------


def test_unknown_token_is_refused_generically(client, db):
    seeded = seed(db, position=1)

    response = post(client, "not-a-real-token")

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_an_invalid_token_is_indistinguishable_from_an_ineligible_state(client, db):
    """A guessed token and a real-but-unusable invitation produce the same body.

    Section 9 (page 12) requires an invalid link to answer without revealing
    whether a candidate exists, so the two responses must be byte-identical.
    """

    seeded = seed(db, position=1, attempt_status=AttemptStatus.SUBMITTED)
    unknown = post(client, "not-a-real-token")
    ineligible = post(client, seeded.token)

    assert unknown.status_code == ineligible.status_code == 409
    assert unknown.json() == ineligible.json()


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
def test_attempts_that_are_not_in_progress_are_refused(client, db, status):
    """Every non-running status is refused, and the row is left alone.

    ``NOT_STARTED`` is the case that matters most: the first question must not be
    reachable before startup has activated the attempt.
    """

    seeded = seed(db, position=1, attempt_status=status)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}
    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_an_in_progress_attempt_past_its_deadline_is_refused(client, db):
    """Issue #85 reports EXPIRED, not IN_PROGRESS, once the server deadline passes."""

    seeded = seed(db, position=1, deadline_at=NOW - timedelta(minutes=1))

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_an_in_progress_attempt_without_a_clock_is_refused(client, db):
    """A running row missing its start or deadline is corrupt, not deliverable."""

    seeded = seed(db, position=1, started_at=None)

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_a_cancelled_invitation_is_refused(client, db):
    seeded = seed(db, position=1, invitation_status=InvitationStatus.CANCELLED)

    assert post(client, seeded.token).status_code == 409


def test_a_cancelled_exam_is_refused(client, db):
    seeded = seed(db, position=1, exam_status=ExamStatus.CANCELLED)

    assert post(client, seeded.token).status_code == 409


def test_an_expired_invitation_is_refused(client, db):
    """An expired link is refused when the attempt has not started.

    The expiry is seeded as a real past instant, not as a status flag. Issue #85
    refuses a not-yet-started invitation when ``now >= invitation.expires_at``,
    so this row is expired by its timestamp and the refusal is the service's own
    rule rather than a value the test asserted into existence.

    Issue #85 deliberately lets a running attempt outlive its link window: the
    attempt's own server deadline is the authority for the end of a started
    attempt, so an ``In Progress`` row keeps delivering. This test therefore
    uses a ``Not Started`` attempt, where the invitation's expiry is the rule
    that decides.
    """

    seeded = seed(
        db,
        position=1,
        attempt_status=AttemptStatus.NOT_STARTED,
        invitation_status=InvitationStatus.EXPIRED,
        expires_at=NOW - DAY,
    )
    assert as_utc(seeded.invitation.expires_at) < NOW

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_a_running_attempt_outlives_its_link_window(client, db):
    """A started attempt keeps delivering after the link window closes.

    Section 5.3 makes the attempt's own deadline the authority once it is
    running, so an expired invitation must not cut a live attempt short. The
    invitation here is expired by its timestamp (a real past instant) while the
    attempt deadline is still ahead, which is exactly the window this rule
    covers. This is the counterpart to the test above: together they pin the
    boundary rather than one side of it.
    """

    seeded = seed(
        db,
        position=1,
        invitation_status=InvitationStatus.EXPIRED,
        expires_at=NOW - DAY,
        deadline_at=NOW + DAY,
    )
    assert as_utc(seeded.invitation.expires_at) < NOW
    assert as_utc(seeded.attempt.deadline_at) > NOW

    response = post(client, seeded.token)

    assert response.status_code == 200
    assert response.json()["position"] == 1


def test_an_attempt_that_does_not_exist_yet_is_refused(client, db):
    """An eligible invitation with no prepared attempt has no question to show.

    The attempt's order rows are removed first: Issue #123's composite foreign
    keys make them depend on the attempt, so deleting the attempt while they
    exist would be refused by the database rather than by the route.
    """

    seeded = seed(db, position=1)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == seeded.attempt.id
        )
    )
    db.delete(seeded.attempt)
    db.commit()

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


# ---------------------------------------------------------------------------
# 3. Missing, uninitialized, and invalid persisted positions
# ---------------------------------------------------------------------------


def test_a_null_current_position_is_refused_without_falling_back_to_one(client, db, isolated_database):
    """A NULL position is refused, and position 1 is provably not substituted.

    The second half of this test is the important half. It writes position 1 and
    asserts the request then succeeds, so an implementation that defaulted a NULL
    to 1 would return 200 on the first call and fail here. Without that pairing
    the first assertion alone would pass against a fallback implementation.
    """

    seeded = seed(db, position=1)
    corrupt_row(
        isolated_database,
        db,
        "UPDATE assessment_attempts SET current_question_position = NULL WHERE id = :attempt_id",
        {"attempt_id": seeded.attempt.id},
    )

    refused = post(client, seeded.token)
    assert refused.status_code == 409
    assert refused.json() == {"detail": UNAVAILABLE_DETAIL}

    # The same attempt, now with a legitimate position 1, does serve a question.
    corrupt_row(
        isolated_database,
        db,
        "UPDATE assessment_attempts SET current_question_position = 1 WHERE id = :attempt_id",
        {"attempt_id": seeded.attempt.id},
    )
    served = post(client, seeded.token)
    assert served.status_code == 200
    assert served.json()["position"] == 1


@pytest.mark.parametrize("position", [0, -1, -3])
def test_zero_and_negative_positions_are_refused(client, db, isolated_database, position):
    """A non-positive position names no question and is never repaired."""

    seeded = seed(db, position=1)
    corrupt_row(
        isolated_database,
        db,
        "UPDATE assessment_attempts SET current_question_position = :position WHERE id = :attempt_id",
        {"position": position, "attempt_id": seeded.attempt.id},
    )
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}
    # The corrupt value is reported, not corrected.
    assert attempt_snapshot(db, seeded.attempt.id) == before
    assert db.get(AssessmentAttempt, seeded.attempt.id).current_question_position == position


def test_a_position_beyond_the_persisted_order_is_refused(client, db):
    """A positive position with no order row is inconsistent data, not a lookup miss."""

    seeded = seed(db, question_count=3, position=99)

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_a_position_with_no_question_order_at_all_is_refused(client, db):
    """An attempt whose order was never persisted has nothing to deliver."""

    seeded = seed(db, position=1)
    db.execute(
        AttemptQuestionOrder.__table__.delete().where(
            AttemptQuestionOrder.attempt_id == seeded.attempt.id
        )
    )
    db.commit()

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


def test_an_order_row_naming_another_invitations_question_is_refused(client, db, isolated_database):
    """An order row pointing outside the invitation fails closed, not open.

    The composite foreign keys normally forbid this; the corruption is written
    with foreign keys off so the service's own snapshot guard is what refuses.
    """

    seeded = seed(db, position=1)

    other_exam = Exam(
        name=f"Other {generate_invitation_token()[:8]}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=seeded.exam.created_by_hr_user_id,
    )
    db.add(other_exam)
    db.flush()
    other_invitation = ExamInvitation(
        candidate_id=seeded.candidate.id,
        exam_id=other_exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.PENDING,
        created_at=NOW - DAY,
        expires_at=NOW + DAY,
        identity_verified_at=NOW - timedelta(minutes=5),
    )
    db.add(other_invitation)
    db.flush()
    other_question = ExamQuestion(
        exam_invitation_id=other_invitation.id,
        text="Another invitation's question",
        score=5,
    )
    db.add(other_question)
    db.commit()

    raw = isolated_database.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        cursor.execute(
            "UPDATE attempt_question_orders SET exam_question_id = ? "
            "WHERE attempt_id = ? AND position = 1",
            (other_question.id, seeded.attempt.id),
        )
        raw.commit()
        cursor.execute("PRAGMA foreign_keys=ON")
        raw.commit()
        cursor.close()
    finally:
        raw.close()

    response = post(client, seeded.token)

    assert response.status_code == 409
    assert response.json() == {"detail": UNAVAILABLE_DETAIL}


# ---------------------------------------------------------------------------
# 4. Response data restrictions
# ---------------------------------------------------------------------------


def test_response_carries_only_candidate_authorized_fields(client, db):
    """The body is exactly the CandidateQuestion contract, nothing beside it."""

    seeded = seed(db, position=1)

    body = post(client, seeded.token).json()

    assert set(body) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }
    for option in body["options"]:
        assert set(option) == {"id", "option_text", "position"}


def test_response_exposes_no_answers_scores_or_identifiers(client, db):
    """No answer key, score, or invitation/candidate/exam/attempt id leaks."""

    seeded = seed(db, position=1)

    body = post(client, seeded.token).json()
    serialized = str(body).lower()

    for forbidden in (
        "is_correct",
        "correct",
        "answer",
        "score",
        "candidate_id",
        "invitation_id",
        "exam_id",
        "attempt_id",
        "token",
        "token_hash",
        "hr_",
    ):
        assert forbidden not in serialized, f"the response exposes {forbidden}"

    # The ids that do appear must be exactly the question's own id and its
    # options' ids, and nothing else. Comparing against the real rows is the
    # only sound form of this check: every table here starts its primary key at
    # 1, so a bare "1" in the body is the question's id and would collide
    # numerically with an invitation or candidate id. What matters is that no
    # *other* id is present, which an exact set proves and a value scan cannot.
    expected_question = question_at(db, seeded.attempt.id, 1)
    expected_option_ids = {
        option.id
        for option in db.scalars(
            select(ExamQuestionOption).where(
                ExamQuestionOption.exam_question_id == expected_question.id
            )
        ).all()
    }
    assert body["id"] == expected_question.id
    assert {option["id"] for option in body["options"]} == expected_option_ids
    assert len(body["options"]) == len(expected_option_ids)
    assert seeded.candidate.email not in serialized
    assert seeded.candidate.phone not in serialized


def test_response_never_contains_the_raw_token(client, db):
    seeded = seed(db, position=1)

    response = post(client, seeded.token)

    assert seeded.token not in response.text
    assert hash_invitation_token(seeded.token) not in response.text


# ---------------------------------------------------------------------------
# 5. Re-entry consistency
# ---------------------------------------------------------------------------


def test_re_entry_returns_the_same_persisted_question(client, db):
    """Repeating the request while In Progress returns the identical question."""

    seeded = seed(db, position=2)

    first = post(client, seeded.token)
    second = post(client, seeded.token)
    third = post(client, seeded.token)

    assert first.status_code == second.status_code == third.status_code == 200
    assert first.json() == second.json() == third.json()
    assert first.json()["position"] == 2


def test_re_entry_does_not_advance_the_position(client, db):
    """Three retrievals leave the cursor exactly where it was."""

    seeded = seed(db, position=1)
    before = attempt_snapshot(db, seeded.attempt.id)

    for _ in range(3):
        assert post(client, seeded.token).status_code == 200

    assert attempt_snapshot(db, seeded.attempt.id) == before
    assert db.get(AssessmentAttempt, seeded.attempt.id).current_question_position == 1


def test_re_entry_restores_the_saved_answer_without_resetting_attempt_timing(client, db):
    seeded = seed(db, position=2)
    question_id = question_id_at(db, seeded.attempt.id, 2)
    option = db.scalar(
        select(ExamQuestionOption)
        .where(
            ExamQuestionOption.exam_invitation_id == seeded.invitation.id,
            ExamQuestionOption.exam_question_id == question_id,
        )
        .order_by(ExamQuestionOption.position)
    )
    seeded.attempt.started_at = NOW - timedelta(minutes=7)
    seeded.attempt.deadline_at = NOW + timedelta(minutes=13)
    db.add(
        CandidateAnswer(
            attempt_id=seeded.attempt.id,
            exam_question_id=question_id,
            selected_option_id=option.id,
            submitted_at=NOW - timedelta(minutes=1),
        )
    )
    db.commit()
    before_attempt = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token)

    assert response.status_code == 200
    assert response.json()["id"] == question_id
    assert response.json()["selected_option_id"] == option.id
    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt


def test_a_later_position_is_returned_after_the_cursor_moves(client, db):
    """The endpoint follows the persisted cursor; it does not pin the first read.

    Advancing belongs to the Next Question flow (#130/#131). This test moves the
    column the way that flow will and proves the endpoint reads the new value
    rather than caching the earlier one.
    """

    seeded = seed(db, question_count=3, position=1)
    assert post(client, seeded.token).json()["position"] == 1

    seeded.attempt.current_question_position = 2
    db.commit()

    body = post(client, seeded.token).json()
    assert body["position"] == 2
    assert body["id"] == question_id_at(db, seeded.attempt.id, 2)


# ---------------------------------------------------------------------------
# 6. Attempts to supply a position
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"position": 3},
        {"position": 1},
        {"current_question_position": 3},
        {"attempt_id": 1},
        {"candidate_id": 1},
        {"exam_id": 1},
        {"question_id": 1},
        {"index": 2},
    ],
)
def test_a_candidate_supplied_position_or_identifier_is_rejected(client, db, extra):
    """Any extra field is a 422: the request contract has no place for one.

    ``InvitationValidationRequest`` is a StrictModel with ``extra="forbid"``, so
    the handler never runs and the supplied value cannot influence selection.
    """

    seeded = seed(db, question_count=4, position=1)

    response = post(client, seeded.token, **extra)

    assert response.status_code == 422
    assert seeded.token not in response.text


def test_a_supplied_position_cannot_reach_the_retrieval_service(client, db, monkeypatch):
    """Even a smuggled position is ignored: the service is called with the row's value.

    The schema already blocks this at the HTTP boundary, so this test bypasses it
    and calls the route function directly with a ``position`` attribute set on the
    request object. It proves the handler reads the position from the attempt and
    never from the request, which is the guarantee that survives a future schema
    change.

    The request is built as the current contract's ``CandidateSessionRequest``,
    which is what the route actually accepts: the token plus the session
    ownership credentials. It carries the owning session, because the handler
    calls ``require_active_session`` before it reads the position -- a request
    without valid credentials would be refused before the position was ever
    consulted, and the test would prove nothing about position handling.
    """

    from app.api.v1 import candidates as candidates_module

    seeded = seed(db, question_count=4, position=1)

    calls = []
    real = candidates_module.get_candidate_current_question

    def spy(db_session, attempt_id, position):
        calls.append((attempt_id, position))
        return real(db_session, attempt_id, position)

    monkeypatch.setattr(candidates_module, "get_candidate_current_question", spy)

    request = CandidateSessionRequest(
        token=seeded.token,
        session_id=TEST_SESSION_ID,
        session_generation=1,
    )
    # Smuggle the field the schema forbids, as a hostile caller would if the
    # contract ever loosened.
    object.__setattr__(request, "position", 4)

    result = candidates_module.get_current_question(request, db)

    assert calls == [(seeded.attempt.id, 1)]
    assert result.position == 1
    assert result.id == question_id_at(db, seeded.attempt.id, 1)


def test_a_supplied_position_cannot_reach_a_later_question_over_http(client, db):
    """The HTTP path cannot reach position 2 while the cursor is at position 1."""

    seeded = seed(db, question_count=4, position=1)

    for extra in ({"position": 2}, {"position": 4}, {"position": 99}):
        response = post(client, seeded.token, **extra)
        assert response.status_code == 422

    body = post(client, seeded.token).json()
    assert body["position"] == 1
    assert body["id"] == question_id_at(db, seeded.attempt.id, 1)


# ---------------------------------------------------------------------------
# 7. State immutability
# ---------------------------------------------------------------------------


def test_retrieval_changes_no_attempt_field(client, db):
    seeded = seed(db, position=2)
    before = attempt_snapshot(db, seeded.attempt.id)

    assert post(client, seeded.token).status_code == 200

    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_retrieval_does_not_change_the_persisted_order(client, db):
    seeded = seed(db, question_count=4, position=1)
    before = ordered_question_ids(db, seeded.attempt.id)

    assert post(client, seeded.token).status_code == 200

    assert ordered_question_ids(db, seeded.attempt.id) == before
    assert len(before) == 4


def test_retrieval_writes_no_attempt_event(client, db):
    """Retrieval is not a lifecycle transition, so it records no event."""

    seeded = seed(db, position=1)

    assert post(client, seeded.token).status_code == 200

    db.expire_all()
    events = db.scalars(
        select(AttemptEvent).where(AttemptEvent.attempt_id == seeded.attempt.id)
    ).all()
    assert events == []


def test_a_refused_request_changes_no_state(client, db):
    """A refusal leaves the attempt, invitation, and order exactly as they were."""

    seeded = seed(db, position=1, attempt_status=AttemptStatus.NOT_STARTED)
    before_attempt = attempt_snapshot(db, seeded.attempt.id)
    before_order = ordered_question_ids(db, seeded.attempt.id)
    before_invitation = (
        seeded.invitation.status,
        seeded.invitation.expires_at,
        seeded.invitation.failed_identity_attempts,
    )

    for token in (seeded.token, "unknown-token", "another-unknown"):
        assert post(client, token).status_code == 409

    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt
    assert ordered_question_ids(db, seeded.attempt.id) == before_order
    db.expire_all()
    invitation = db.get(ExamInvitation, seeded.invitation.id)
    assert (
        invitation.status,
        invitation.expires_at,
        invitation.failed_identity_attempts,
    ) == before_invitation


def test_retrieval_creates_no_attempt(client, db):
    """The endpoint never prepares an attempt; startup owns that."""

    seeded = seed(db, position=1)
    before = db.scalar(
        select(AssessmentAttempt.id).where(
            AssessmentAttempt.exam_invitation_id == seeded.invitation.id
        )
    )

    assert post(client, seeded.token).status_code == 200

    after = db.scalars(
        select(AssessmentAttempt.id).where(
            AssessmentAttempt.exam_invitation_id == seeded.invitation.id
        )
    ).all()
    assert after == [before]


# ---------------------------------------------------------------------------
# 8. Token secrecy in logs
# ---------------------------------------------------------------------------


def test_raw_token_never_appears_in_logs(client, db, caplog):
    """Every path is exercised at DEBUG, and the token appears in none of it."""

    seeded = seed(db, position=1)
    ineligible = seed(db, position=1, attempt_status=AttemptStatus.SUBMITTED)

    with caplog.at_level(logging.DEBUG):
        assert post(client, seeded.token).status_code == 200
        assert post(client, ineligible.token).status_code == 409
        assert post(client, "unknown-token").status_code == 409
        assert client.post(ENDPOINT, json={}).status_code == 422
        assert client.post(ENDPOINT, json={"token": "   ", "session_id": TEST_SESSION_ID, "session_generation": 1}).status_code == 422

    assert seeded.token not in caplog.text
    assert ineligible.token not in caplog.text
    assert hash_invitation_token(seeded.token) not in caplog.text


def test_the_success_log_line_carries_no_credential(client, db, caplog):
    """The one line the route writes names the attempt and the position only."""

    seeded = seed(db, position=1)

    with caplog.at_level(logging.INFO):
        assert post(client, seeded.token).status_code == 200

    served = [
        record.getMessage()
        for record in caplog.records
        if "candidate_current_question_served" in record.getMessage()
    ]
    assert len(served) == 1
    assert f"attempt_id={seeded.attempt.id}" in served[0]
    assert "position=1" in served[0]
    assert seeded.token not in served[0]


# ---------------------------------------------------------------------------
# 9. Malformed requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"token": ""},
        {"token": "   "},
        {"token": None},
        {"token": 12345},
        {"token": ["a"]},
    ],
)
def test_malformed_requests_are_rejected(client, db, payload):
    seeded = seed(db, position=1)

    response = client.post(ENDPOINT, json=payload)

    assert response.status_code == 422
    assert seeded.token not in response.text


def test_whitespace_around_a_valid_token_is_tolerated(client, db):
    """The service strips the token before hashing, as Issue #85 documents."""

    seeded = seed(db, position=1)

    response = post(client, f"  {seeded.token}  ")

    assert response.status_code == 200
    assert response.json()["position"] == 1
