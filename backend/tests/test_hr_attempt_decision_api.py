"""API tests for the Issue #162 HR attempt decision endpoint.

These tests drive the real FastAPI application through ``TestClient`` with the
database dependency overridden to an in-memory SQLite session, following the
established ``test_hr_exam_attempt_listing_api`` pattern. Authentication is not
simulated: a real session row is issued and a real bearer token is sent, so the
``get_authenticated_hr`` dependency runs its own validation and the actor the
service receives is the one the production path would build.

What is asserted here is the boundary, not the business rules. Eligibility,
decision validation, and the three-column write belong to Issue #161 and are
covered by ``test_hr_attempt_decision``; this file proves the endpoint maps them
to the right status code, commits once, rolls back on every failure, and never
lets a client supply the administrator or the timestamp.

Persistence is checked by reading the row back with raw SQL rather than through
the ORM, so a test cannot be satisfied by an in-memory object that was never
written.

Schema
------
The SQLite schema is created from the real ORM metadata, not from hand-written
DDL. A hand-written copy drifts the moment a column is added to a model: this
suite was written when ``assessment_attempts`` ended at
``active_session_id_hash``, and Issue #144's follow-up added
``previous_session_id_hash`` and ``session_generation``. The stale copy made the
service's own SELECT fail with ``no such column``, which surfaced as a 500 on
every success-path test. Building from ``Base.metadata`` means a new column
arrives in the test database without anyone remembering to edit a DDL string.
"""

import os
import time
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.hr_auth import get_authenticated_hr  # noqa: E402
from app.api.v1 import hr_attempt_decision as decision_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.base import Base  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models import AttemptEvent, ExamQuestionOption  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.user_session import (  # noqa: E402
    AuthenticatedHR,
    issue_session,
)

PASSWORD = "a-very-strong-password"
URL = "/api/v1/hr/attempts/{attempt_id}/decision"

ELIGIBLE_STATUSES = ["Submitted", "Timed Out", "Interrupted"]
INELIGIBLE_STATUSES = ["Not Started", "In Progress", "Cancelled"]
RECORDABLE_DECISIONS = ["Accepted", "Rejected", "Needs Review"]


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    """Render PostgreSQL ``JSONB`` as SQLite ``JSON`` so the real model creates."""

    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    """Render ``BigInteger`` as ``INTEGER`` so SQLite autoincrements the id.

    SQLite only generates a value for an ``INTEGER PRIMARY KEY``; a ``BIGINT``
    primary key would be left without one. This is the same accommodation
    ``test_assessment_startup_orchestration_service`` makes.
    """

    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    """Create the real ORM schema on SQLite with the two dialect accommodations.

    Mirrors ``test_assessment_startup_orchestration_service._create_schema``:
    the JSONB server default and the partial unique index on
    ``exam_question_options`` are not expressible on SQLite, so both are set
    aside for the duration of ``create_all`` and restored afterwards. The model
    metadata is left exactly as declared, and the real migrated schema is what
    the PostgreSQL suites exercise.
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
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(engine)
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


def make_actor(db, username="hr1", role=HRRole.HR):
    """Persist one staff account and return its bearer headers plus its id."""

    role_value = role.value if isinstance(role, HRRole) else role
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Recruiter",
        role=role_value,
    )
    db.add(user)
    db.commit()
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}, user.id


def seed_attempt(db, attempt_id=11, status="Submitted", candidate_id=1, creator_id=None):
    """Insert one exam, candidate, invitation, and attempt in the requested status.

    The full chain is seeded because the real schema enforces it: ``exams`` needs
    a creator, and ``assessment_attempts`` carries the composite
    ``(exam_invitation_id, candidate_id, exam_id)`` foreign key into
    ``exam_invitations``. The hand-written DDL this file used to carry never
    declared that key, so the omission went unnoticed until the schema was built
    from the ORM metadata.
    """

    if creator_id is None:
        creator_id = db.execute(
            text("SELECT id FROM users ORDER BY id LIMIT 1")
        ).scalar()
        if creator_id is None:
            creator_id = db.execute(
                text(
                    "INSERT INTO users (username, password_hash, first_name, "
                    "last_name, position, role) "
                    "VALUES ('seed-owner', 'hash', 'Seed', 'Owner', "
                    "'Recruiter', 'HR') RETURNING id"
                )
            ).scalar()

    db.execute(
        text(
            "INSERT OR IGNORE INTO exams (id, name, status, duration_minutes, "
            "available_from, available_until, created_by_hr_user_id) "
            "VALUES (100, 'Exam 100', 'Published', 25, "
            "'2026-03-01 09:00:00', '2026-03-02 09:00:00', :creator_id)"
        ),
        {"creator_id": creator_id},
    )
    db.execute(
        text(
            "INSERT OR IGNORE INTO candidates (id, first_name, last_name, email, phone) "
            "VALUES (:id, 'Sara', 'Ahmadi', 'sara@example.test', '+10000000001')"
        ),
        {"id": candidate_id},
    )
    db.execute(
        text(
            "INSERT INTO exam_invitations "
            "(id, candidate_id, exam_id, token_hash, status, created_at, expires_at) "
            "VALUES (:id, :candidate_id, 100, :token_hash, 'Accepted', "
            "'2026-03-01 08:00:00', '2026-03-02 09:00:00')"
        ),
        {
            "id": attempt_id,
            "candidate_id": candidate_id,
            "token_hash": f"token-hash-{attempt_id}",
        },
    )
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status, created_at, "
            "started_at, completed_at) "
            "VALUES (:id, 100, :candidate_id, :invitation_id, :status, "
            "'2026-03-01 08:00:00', '2026-03-01 09:00:00', '2026-03-01 09:10:00')"
        ),
        {
            "id": attempt_id,
            "candidate_id": candidate_id,
            "invitation_id": attempt_id,
            "status": status,
        },
    )
    db.commit()


def decision_row(db, attempt_id):
    """Read the three decision columns straight from the table."""

    return db.execute(
        text(
            "SELECT hr_decision, hr_decided_by_id, hr_decision_updated_at "
            "FROM assessment_attempts WHERE id = :id"
        ),
        {"id": attempt_id},
    ).one()


def post(client, attempt_id, headers, body):
    return client.post(URL.format(attempt_id=attempt_id), json=body, headers=headers)


# ---------------------------------------------------------------------------
# Success paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("decision", RECORDABLE_DECISIONS)
def test_each_recordable_decision_is_accepted(client, db, decision):
    headers, admin_id = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": decision})

    assert response.status_code == 200
    assert response.json()["hr_decision"] == decision
    assert response.json()["attempt_id"] == 11
    assert response.json()["hr_decided_by_id"] == admin_id


@pytest.mark.parametrize("status", ELIGIBLE_STATUSES)
def test_each_eligible_status_accepts_a_decision(client, db, status):
    headers, admin_id = make_actor(db)
    seed_attempt(db, status=status)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 200
    assert response.json()["hr_decided_by_id"] == admin_id
    assert decision_row(db, 11).hr_decision == "Accepted"


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_hr_role_may_record_a_decision(client, db, role):
    headers, admin_id = make_actor(db, username=f"hr-{role.value}", role=role)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": "Needs Review"})

    assert response.status_code == 200
    assert response.json()["hr_decided_by_id"] == admin_id


def test_the_response_carries_exactly_the_four_approved_fields(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert set(response.json()) == {
        "attempt_id",
        "hr_decision",
        "hr_decided_by_id",
        "hr_decision_updated_at",
    }


def test_the_administrator_is_the_authenticated_account(client, db):
    first_headers, first_id = make_actor(db, username="first", role=HRRole.HR)
    second_headers, second_id = make_actor(
        db, username="second", role=HRRole.HR_ADMIN
    )
    seed_attempt(db)

    first = post(client, 11, first_headers, {"decision": "Accepted"})
    second = post(client, 11, second_headers, {"decision": "Rejected"})

    assert first.json()["hr_decided_by_id"] == first_id
    assert second.json()["hr_decided_by_id"] == second_id
    assert first_id != second_id


def test_the_timestamp_is_generated_by_the_backend(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db)

    before = datetime.now(timezone.utc)
    response = post(client, 11, headers, {"decision": "Accepted"})
    after = datetime.now(timezone.utc)

    stamped = datetime.fromisoformat(response.json()["hr_decision_updated_at"])
    assert stamped.tzinfo is not None
    assert stamped.utcoffset().total_seconds() == 0
    assert before <= stamped <= after


def test_a_new_decision_replaces_the_previous_decision_and_metadata(client, db):
    first_headers, first_id = make_actor(db, username="first")
    second_headers, second_id = make_actor(db, username="second")
    seed_attempt(db)

    first = post(client, 11, first_headers, {"decision": "Accepted"})
    time.sleep(0.002)
    second = post(client, 11, second_headers, {"decision": "Rejected"})

    assert first.status_code == 200 and second.status_code == 200
    assert second.json()["hr_decision"] == "Rejected"
    assert second.json()["hr_decided_by_id"] == second_id
    assert second.json()["hr_decided_by_id"] != first_id
    assert second.json()["hr_decision_updated_at"] > first.json()[
        "hr_decision_updated_at"
    ]

    row = decision_row(db, 11)
    assert row.hr_decision == "Rejected"
    assert row.hr_decided_by_id == second_id


def test_the_decision_is_committed_and_readable_from_the_table(client, db):
    headers, admin_id = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 200
    row = decision_row(db, 11)
    assert row.hr_decision == "Accepted"
    assert row.hr_decided_by_id == admin_id
    assert row.hr_decision_updated_at is not None


def test_only_the_targeted_attempt_is_changed(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_attempt(db, attempt_id=12, candidate_id=2)

    post(client, 11, headers, {"decision": "Accepted"})

    assert decision_row(db, 11).hr_decision == "Accepted"
    assert decision_row(db, 12).hr_decision == "Unset"


def test_no_event_or_history_row_is_written(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db)

    post(client, 11, headers, {"decision": "Accepted"})

    assert db.execute(text("SELECT COUNT(*) FROM attempt_events")).scalar() == 0


# ---------------------------------------------------------------------------
# Rejected decisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision",
    ["Unset", "unset", "ACCEPTED", "accepted", "Maybe", "", "NeedsReview"],
    ids=[
        "unset",
        "unset-lower",
        "accepted-upper",
        "accepted-lower",
        "unknown",
        "empty",
        "no-space",
    ],
)
def test_unset_and_unknown_decisions_are_rejected(client, db, decision):
    headers, _ = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": decision})

    assert response.status_code == 422
    assert decision_row(db, 11).hr_decision == "Unset"
    assert decision_row(db, 11).hr_decided_by_id is None


@pytest.mark.parametrize("decision", [None, 1, True, [], {}])
def test_a_non_string_decision_is_rejected(client, db, decision):
    headers, _ = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": decision})

    assert response.status_code == 422
    assert decision_row(db, 11).hr_decision == "Unset"


def test_a_missing_decision_field_is_rejected(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {})

    assert response.status_code == 422
    assert decision_row(db, 11).hr_decision == "Unset"


@pytest.mark.parametrize(
    "extra",
    [
        {"hr_decided_by_id": 999},
        {"admin_id": 999},
        {"hr_decision_updated_at": "2020-01-01T00:00:00Z"},
        {"decided_by": 999},
        {"attempt_id": 12},
    ],
    ids=[
        "hr-decided-by-id",
        "admin-id",
        "hr-decision-updated-at",
        "decided-by",
        "attempt-id",
    ],
)
def test_client_supplied_administrator_or_timestamp_is_rejected(client, db, extra):
    headers, admin_id = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": "Accepted", **extra})

    assert response.status_code == 422
    row = decision_row(db, 11)
    assert row.hr_decision == "Unset"
    assert row.hr_decided_by_id is None
    assert row.hr_decision_updated_at is None


def test_a_rejected_extra_field_does_not_echo_its_value(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db)

    response = post(client, 11, headers, {"decision": "Accepted", "admin_id": 987654})

    assert response.status_code == 422
    assert "987654" not in response.text


# ---------------------------------------------------------------------------
# Ineligible statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", INELIGIBLE_STATUSES)
def test_each_ineligible_status_is_refused_with_409(client, db, status):
    headers, _ = make_actor(db)
    seed_attempt(db, status=status)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Attempt status does not allow an HR decision"
    }
    row = decision_row(db, 11)
    assert row.hr_decision == "Unset"
    assert row.hr_decided_by_id is None
    assert row.hr_decision_updated_at is None


def test_the_409_does_not_disclose_the_attempt_status(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db, status="Cancelled")

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 409
    assert "Cancelled" not in response.text


# ---------------------------------------------------------------------------
# Missing attempt
# ---------------------------------------------------------------------------


def test_a_missing_attempt_returns_404(client, db):
    headers, _ = make_actor(db)

    response = post(client, 999, headers, {"decision": "Accepted"})

    assert response.status_code == 404
    assert response.json() == {"detail": "Attempt not found"}


def test_a_missing_attempt_writes_nothing(client, db):
    headers, _ = make_actor(db)
    seed_attempt(db, attempt_id=11)

    post(client, 999, headers, {"decision": "Accepted"})

    assert decision_row(db, 11).hr_decision == "Unset"
    assert db.execute(text("SELECT COUNT(*) FROM assessment_attempts")).scalar() == 1


# ---------------------------------------------------------------------------
# Authentication and authorization
# ---------------------------------------------------------------------------


def test_missing_authentication_is_rejected(client, db):
    seed_attempt(db)

    response = client.post(URL.format(attempt_id=11), json={"decision": "Accepted"})

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}
    assert decision_row(db, 11).hr_decision == "Unset"


@pytest.mark.parametrize(
    "header",
    ["Bearer", "Bearer ", "Basic abc", "Bearer a b", "not-a-token"],
    ids=["no-token", "empty-token", "wrong-scheme", "space-in-token", "garbage"],
)
def test_malformed_credentials_are_rejected(client, db, header):
    seed_attempt(db)

    response = client.post(
        URL.format(attempt_id=11),
        json={"decision": "Accepted"},
        headers={"Authorization": header},
    )

    assert response.status_code == 401
    assert decision_row(db, 11).hr_decision == "Unset"


@pytest.mark.parametrize(
    "role",
    ["TechnicalSupport", None],
    ids=["technical-support", "role-less-account"],
)
def test_non_hr_identities_are_rejected_before_the_service(client, db, role, monkeypatch):
    """A staff account that is not HR never reaches the decision service.

    ``TechnicalSupport`` is the other real persisted staff role. A role-less
    account is the second real state: ``users.role`` is nullable, and the
    dependency treats a missing role as unauthenticated rather than as an
    implicit HR identity. There is deliberately no ``candidate`` case here --
    candidates are rows in ``candidates``, not staff accounts, and the real
    ``ck_users_role_allowed`` constraint refuses that string outright.
    """

    username = f"denied-{role or 'no-role'}"
    headers, _ = make_actor(db, username=username, role=role)
    seed_attempt(db)

    def must_not_run(*args, **kwargs):
        raise AssertionError("the decision service must not run")

    monkeypatch.setattr(decision_module, "record_hr_decision", must_not_run)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 401
    assert decision_row(db, 11).hr_decision == "Unset"


def test_an_authorization_failure_from_the_service_is_403(client, db, monkeypatch):
    headers, _ = make_actor(db)
    seed_attempt(db)

    def refuse(*args, **kwargs):
        raise decision_module.HRAttemptDecisionAuthorizationError("no")

    monkeypatch.setattr(decision_module, "record_hr_decision", refuse)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 403
    assert response.json() == {
        "detail": "Recording an HR decision is not permitted"
    }
    assert decision_row(db, 11).hr_decision == "Unset"


# ---------------------------------------------------------------------------
# Database failures
# ---------------------------------------------------------------------------


def test_a_service_database_failure_returns_a_safe_500(client, db, monkeypatch):
    headers, _ = make_actor(db)
    seed_attempt(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("secret SQL and bound parameters")

    monkeypatch.setattr(decision_module, "record_hr_decision", fail)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 500
    assert response.json() == {"detail": "HR decision could not be recorded"}
    assert "secret SQL" not in response.text
    assert "bound parameters" not in response.text
    assert decision_row(db, 11).hr_decision == "Unset"


def test_a_commit_failure_returns_500_and_persists_nothing(client, db, monkeypatch):
    headers, admin_id = make_actor(db)
    seed_attempt(db)

    def fail_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", fail_commit)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 500
    assert response.json() == {"detail": "HR decision could not be recorded"}

    # The rollback in the handler must have discarded the flushed decision, so
    # the row is back to its untouched state once the monkeypatch is removed.
    monkeypatch.undo()
    row = decision_row(db, 11)
    assert row.hr_decision == "Unset"
    assert row.hr_decided_by_id is None
    assert row.hr_decision_updated_at is None


def test_a_commit_failure_rolls_the_session_back(client, db, monkeypatch):
    headers, _ = make_actor(db)
    seed_attempt(db)

    calls = []
    real_rollback = db.rollback

    def spy_rollback():
        calls.append("rollback")
        return real_rollback()

    monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(SQLAlchemyError("x")))
    monkeypatch.setattr(db, "rollback", spy_rollback)

    post(client, 11, headers, {"decision": "Accepted"})

    assert calls == ["rollback"]


@pytest.mark.parametrize(
    "error_name",
    [
        "HRAttemptDecisionAuthorizationError",
        "HRAttemptDecisionInvalidDecisionError",
        "HRAttemptDecisionNotFoundError",
        "HRAttemptDecisionIneligibleStatusError",
    ],
)
def test_every_domain_error_rolls_back(client, db, monkeypatch, error_name):
    headers, _ = make_actor(db)
    seed_attempt(db)

    calls = []
    real_rollback = db.rollback

    def spy_rollback():
        calls.append("rollback")
        return real_rollback()

    error_class = getattr(decision_module, error_name)

    def refuse(*args, **kwargs):
        if error_name == "HRAttemptDecisionIneligibleStatusError":
            from app.models.assessment_attempt import AttemptStatus

            raise error_class("no", current_status=AttemptStatus.CANCELLED)
        raise error_class("no")

    monkeypatch.setattr(decision_module, "record_hr_decision", refuse)
    monkeypatch.setattr(db, "rollback", spy_rollback)

    post(client, 11, headers, {"decision": "Accepted"})

    assert calls == ["rollback"]


# ---------------------------------------------------------------------------
# Delegation
# ---------------------------------------------------------------------------


def test_the_route_delegates_to_the_service_with_the_authenticated_actor(
    client, db, monkeypatch
):
    headers, admin_id = make_actor(db)
    seed_attempt(db)
    captured = {}

    def stub(db_session, actor, *, attempt_id, decision, now_fn=None):
        captured.update(
            db=db_session,
            actor=actor,
            attempt_id=attempt_id,
            decision=decision,
        )
        attempt = db_session.get(
            __import__(
                "app.models.assessment_attempt", fromlist=["AssessmentAttempt"]
            ).AssessmentAttempt,
            attempt_id,
        )
        attempt.hr_decision = "Accepted"
        attempt.hr_decided_by_id = actor.hr_user.id
        attempt.hr_decision_updated_at = datetime.now(timezone.utc)
        db_session.flush()
        return attempt

    monkeypatch.setattr(decision_module, "record_hr_decision", stub)

    response = post(client, 11, headers, {"decision": "Accepted"})

    assert response.status_code == 200
    assert captured["db"] is db
    assert captured["attempt_id"] == 11
    assert captured["decision"] == "Accepted"
    assert isinstance(captured["actor"], AuthenticatedHR)
    assert captured["actor"].hr_user.id == admin_id


def test_the_route_never_passes_an_administrator_or_timestamp(client, db, monkeypatch):
    headers, _ = make_actor(db)
    seed_attempt(db)
    captured = {}

    def stub(*args, **kwargs):
        captured.update(kwargs)
        # A domain error keeps the call inside the handler's own error mapping,
        # so the assertion below reads the arguments without an unhandled
        # exception escaping through the test client.
        raise decision_module.HRAttemptDecisionNotFoundError("stop here")

    monkeypatch.setattr(decision_module, "record_hr_decision", stub)

    post(client, 11, headers, {"decision": "Accepted"})

    assert set(captured) == {"attempt_id", "decision"}
    assert "hr_decided_by_id" not in captured
    assert "hr_decision_updated_at" not in captured


def test_the_service_is_committed_exactly_once(client, db, monkeypatch):
    headers, _ = make_actor(db)
    seed_attempt(db)

    commits = []
    real_commit = db.commit

    def spy_commit():
        commits.append("commit")
        return real_commit()

    monkeypatch.setattr(db, "commit", spy_commit)

    post(client, 11, headers, {"decision": "Accepted"})

    # One commit for the request itself. The fixtures commit before the request
    # is made, and the spy is installed after them, so this counts only the
    # handler's own commit.
    assert commits == ["commit"]
