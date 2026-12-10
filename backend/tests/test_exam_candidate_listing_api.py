"""API tests for the authenticated HR exam-candidate listing endpoint."""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import exams as exams_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.hr_user import HRUser  # noqa: E402
from app.models.exam_invitation import InvitationStatus  # noqa: E402
from app.services.exam_candidate_listing import (  # noqa: E402
    ExamCandidateSummary,
)
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams/{exam_id}/candidates"

DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
    "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
    "revoked_at DATETIME)",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY, candidate_id INTEGER NOT NULL, exam_id INTEGER NOT NULL, "
    "token_hash VARCHAR(64) NOT NULL, status VARCHAR(16) NOT NULL, "
    "created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL)",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, status VARCHAR(16) NOT NULL)",
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)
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


def make_user(db: Session, username: str, role: str | HRRole) -> tuple[HRUser, dict[str, str]]:
    role_value = role.value if isinstance(role, HRRole) else role
    user = HRUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Recruiter" if role_value != "TechnicalSupport" else "Support",
        role=role_value,
    )
    db.add(user)
    db.commit()
    issued = issue_session(db, user.id)
    db.commit()
    return user, {"Authorization": f"Bearer {issued.raw_token}"}


def seed_candidate(db: Session, *, candidate_id: int, first_name: str, last_name: str,
                   email: str | None = None, phone: str | None = None) -> None:
    db.execute(
        text(
            "INSERT INTO candidates (id, first_name, last_name, email, phone) "
            "VALUES (:id, :first_name, :last_name, :email, :phone)"
        ),
        {"id": candidate_id, "first_name": first_name, "last_name": last_name,
         "email": email, "phone": phone},
    )


def seed_invitation(
    db: Session, *, invitation_id: int, candidate_id: int, exam_id: int,
    status: str = "Pending", created_at: str = "2026-01-01 00:00:00",
) -> None:
    db.execute(
        text(
            "INSERT INTO exam_invitations "
            "(id, candidate_id, exam_id, token_hash, status, created_at, expires_at) "
            "VALUES (:id, :candidate_id, :exam_id, :token_hash, :status, :created_at, :expires_at)"
        ),
        {"id": invitation_id, "candidate_id": candidate_id, "exam_id": exam_id,
         "token_hash": f"secret-digest-{invitation_id}", "status": status,
         "created_at": created_at, "expires_at": "2027-01-01 00:00:00"},
    )


def seed_attempt(
    db: Session, *, attempt_id: int, invitation_id: int, candidate_id: int,
    exam_id: int, status: str,
) -> None:
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status)"
        ),
        {"id": attempt_id, "exam_id": exam_id, "candidate_id": candidate_id,
         "invitation_id": invitation_id, "status": status},
    )


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_each_hr_role_can_list_exam_candidates(client, db, role):
    _, headers = make_user(db, f"hr-{role.value}", role)
    seed_candidate(db, candidate_id=1, first_name="Sara", last_name="Ahmadi",
                   email="sara@example.test", phone="+989120000001")
    seed_invitation(db, invitation_id=1, candidate_id=1, exam_id=91, status="Accepted")
    seed_attempt(db, attempt_id=1, invitation_id=1, candidate_id=1,
                 exam_id=91, status="Submitted")
    db.commit()

    response = client.get(URL.format(exam_id=91), headers=headers)

    assert response.status_code == 200
    assert response.json() == [{
        "first_name": "Sara",
        "last_name": "Ahmadi",
        "email": "sara@example.test",
        "phone": "+989120000001",
        "invitation_status": "Accepted",
        "attempt_status": "Submitted",
    }]
    assert not {"id", "candidate_id", "candidate_code", "token", "token_hash",
                "answers", "answer_key", "question_text", "score", "recording"} & set(
        response.json()[0]
    )


def test_endpoint_is_scoped_and_returns_empty_for_exam_without_invitations(client, db):
    _, headers = make_user(db, "hr-scoping", HRRole.HR)
    seed_candidate(db, candidate_id=1, first_name="In", last_name="Scope")
    seed_candidate(db, candidate_id=2, first_name="Out", last_name="Scope")
    seed_invitation(db, invitation_id=1, candidate_id=1, exam_id=10)
    seed_invitation(db, invitation_id=2, candidate_id=2, exam_id=20)
    db.commit()

    scoped = client.get(URL.format(exam_id=10), headers=headers)
    empty = client.get(URL.format(exam_id=30), headers=headers)

    assert scoped.status_code == 200
    assert [row["first_name"] for row in scoped.json()] == ["In"]
    assert empty.status_code == 200
    assert empty.json() == []


@pytest.mark.parametrize("role", ["candidate", "TechnicalSupport"])
def test_candidate_and_technical_support_sessions_are_rejected_before_service(
    client, db, monkeypatch, role
):
    _, headers = make_user(db, f"denied-{role}", role)

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("HR candidate listing service must not run")

    monkeypatch.setattr(exams_module, "list_exam_candidates", must_not_run)

    response = client.get(URL.format(exam_id=10), headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_missing_authentication_is_rejected(client):
    response = client.get(URL.format(exam_id=10))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_route_delegates_to_listing_service_with_database_and_exam_id(
    client, db, monkeypatch
):
    _, headers = make_user(db, "hr-delegate", HRRole.HR_MANAGEMENT)
    captured = {}

    def stub(db_session, *, exam_id):
        captured["db"] = db_session
        captured["exam_id"] = exam_id
        return [ExamCandidateSummary(
            first_name="A", last_name="B", email=None, phone=None,
            invitation_status=InvitationStatus.PENDING,
            attempt_status=None,
        )]

    monkeypatch.setattr(exams_module, "list_exam_candidates", stub)

    response = client.get(URL.format(exam_id=42), headers=headers)

    assert response.status_code == 200
    assert response.json()[0]["first_name"] == "A"
    assert captured == {"db": db, "exam_id": 42}


def test_database_failure_returns_safe_500_without_internal_details(
    client, db, monkeypatch
):
    _, headers = make_user(db, "hr-db-error", HRRole.HR)

    def fail(*_args, **_kwargs):
        raise SQLAlchemyError("secret SQL, token, and bound parameters")

    monkeypatch.setattr(exams_module, "list_exam_candidates", fail)

    response = client.get(URL.format(exam_id=42), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam candidates could not be listed"}
    assert "secret SQL" not in response.text
    assert "token" not in response.text
    assert "bound parameters" not in response.text


def test_listing_request_does_not_flush_commit_or_issue_writes(client, db):
    _, headers = make_user(db, "hr-read-only", HRRole.HR)
    seed_candidate(db, candidate_id=1, first_name="Read", last_name="Only")
    seed_invitation(db, invitation_id=1, candidate_id=1, exam_id=50)
    db.commit()
    writes = []
    flushes = []
    commits = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split(None, 1)[0].lower() != "select":
            writes.append(statement)

    @event.listens_for(db, "before_flush")
    def capture_flush(session, flush_context, instances):
        flushes.append(True)

    @event.listens_for(db, "before_commit")
    def capture_commit(session):
        commits.append(True)

    response = client.get(URL.format(exam_id=50), headers=headers)

    assert response.status_code == 200
    assert writes == []
    assert flushes == []
    assert commits == []
