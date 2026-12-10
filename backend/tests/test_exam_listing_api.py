"""API tests for the authenticated HR exam listing endpoint."""

import os
from datetime import datetime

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
from app.models.exam import ExamStatus  # noqa: E402
from app.services.exam_listing import ExamListingItem  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams"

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
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, exam_template_id INTEGER NULL, "
    "status VARCHAR(16) NOT NULL, duration_minutes INTEGER NOT NULL, "
    "available_from DATETIME NOT NULL, available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL)",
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


def make_user(db: Session, username: str, role: str | HRRole) -> dict[str, str]:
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
    return {"Authorization": f"Bearer {issued.raw_token}"}


def seed_exam(db: Session, exam_id: int, name: str, status: ExamStatus) -> None:
    db.execute(
        text(
            "INSERT INTO exams "
            "(id, name, exam_template_id, status, duration_minutes, available_from, "
            "available_until, created_by_hr_user_id) "
            "VALUES (:id, :name, 9, :status, 25, :start, :end, 42)"
        ),
        {
            "id": exam_id,
            "name": name,
            "status": status.value,
            "start": "2026-01-01 09:00:00",
            "end": "2026-01-01 10:00:00",
        },
    )


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_each_hr_role_can_list_exams_with_safe_fields_and_enum_status(client, db, role):
    headers = make_user(db, f"hr-{role.value}", role)
    seed_exam(db, 3, "Cancelled exam", ExamStatus.CANCELLED)
    seed_exam(db, 1, "Created exam", ExamStatus.CREATED)
    seed_exam(db, 2, "Published exam", ExamStatus.PUBLISHED)
    db.commit()

    response = client.get(URL, headers=headers)

    assert response.status_code == 200
    assert [row["id"] for row in response.json()] == [1, 2, 3]
    assert [row["status"] for row in response.json()] == [
        "Created",
        "Published",
        "Cancelled",
    ]
    assert all(
        set(row)
        == {
            "id",
            "name",
            "status",
            "duration_minutes",
            "available_from",
            "available_until",
        }
        for row in response.json()
    )
    assert all(
        "created_by_hr_user_id" not in row
        and "exam_template_id" not in row
        and "answer" not in " ".join(row).lower()
        for row in response.json()
    )


def test_empty_listing_returns_successful_empty_array(client, db):
    headers = make_user(db, "hr-empty", HRRole.HR)

    response = client.get(URL, headers=headers)

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.parametrize(
    "authorization,role",
    [
        (None, None),
        ("Basic malformed", None),
        ("Bearer malformed token", None),
        ("Bearer AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", None),
        (None, "Candidate"),
        (None, "TechnicalSupport"),
    ],
    ids=["missing", "malformed-scheme", "malformed-token", "unknown-token", "candidate", "technical-support"],
)
def test_invalid_or_non_hr_authentication_is_rejected_before_service(
    client, db, monkeypatch, authorization, role
):
    headers = make_user(db, f"denied-{role}", role) if role else {}
    if authorization is not None:
        headers = {"Authorization": authorization}

    def must_not_run(*_args, **_kwargs):
        raise AssertionError("Exam listing service must not run")

    monkeypatch.setattr(exams_module, "list_hr_exams", must_not_run)

    response = client.get(URL, headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_route_delegates_to_service_with_request_database_session(client, db, monkeypatch):
    headers = make_user(db, "hr-delegate", HRRole.HR_ADMIN)
    captured = {}
    listing = [
        ExamListingItem(
            id=5,
            name="Exam",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=datetime(2026, 1, 1, 9),
            available_until=datetime(2026, 1, 1, 10),
        )
    ]

    def stub(db_session):
        captured["db"] = db_session
        return listing

    monkeypatch.setattr(exams_module, "list_hr_exams", stub)

    response = client.get(URL, headers=headers)

    assert response.status_code == 200
    assert response.json() == [
        {
            "id": 5,
            "name": "Exam",
            "status": "Published",
            "duration_minutes": 25,
            "available_from": "2026-01-01T09:00:00",
            "available_until": "2026-01-01T10:00:00",
        }
    ]
    assert captured == {"db": db}


def test_sqlalchemy_error_returns_fixed_safe_server_error(client, db, monkeypatch):
    headers = make_user(db, "hr-db-error", HRRole.HR)

    def fail(*_args, **_kwargs):
        raise SQLAlchemyError("secret SQL, password, and parameter details")

    monkeypatch.setattr(exams_module, "list_hr_exams", fail)

    response = client.get(URL, headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exams could not be listed"}
    assert "secret SQL" not in response.text
    assert "password" not in response.text
    assert "parameter details" not in response.text


def test_get_listing_performs_no_writes_flushes_or_commits(client, db):
    headers = make_user(db, "hr-read-only", HRRole.HR)
    seed_exam(db, 12, "Read-only exam", ExamStatus.CREATED)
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

    response = client.get(URL, headers=headers)

    assert response.status_code == 200
    assert writes == []
    assert flushes == []
    assert commits == []
