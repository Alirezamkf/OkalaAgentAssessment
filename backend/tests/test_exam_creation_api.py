"""API tests for the Issue #64 exam creation endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router registered in ``app.main``, with only the database session replaced by an
in-memory SQLite session. Every request therefore runs the real authentication
dependency, the real Issue #62 schema, and the real Issue #63 service; nothing
about validation, name allocation, or persistence is simulated.

The SQLite schema mirrors the constraints the alembic migration puts on
``exams``: the name UNIQUE constraint, the duration range, the availability
ordering, and the foreign key to ``users``. Foreign keys are enforced so a
missing creator would fail the same way it fails in production.

Assertions are made on observable HTTP responses and on persisted rows. Where a
behaviour is not observable that way (whether the route committed or only
flushed, on a connection shared by the whole test), the test says so and asserts
the documented ownership contract directly instead.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder when the environment has
# not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import exams as exams_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.hr_user import HRUser  # noqa: E402
from app.services.exam_name import ExamNameConflictError  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams"

AVAILABLE_FROM = "2026-12-01T09:00:00+00:00"
AVAILABLE_UNTIL = "2026-12-01T17:00:00+00:00"

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
]


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)
    # ``expire_on_commit=False`` mirrors ``SessionLocal`` in
    # ``app.database.connection``. It matters here: with the SQLAlchemy default
    # the route's commit expires the instance and the response is re-read from
    # SQLite, which has no timezone-aware storage type and would hand back naive
    # datetimes. Production reads PostgreSQL, which keeps the offset. Mirroring
    # the production session factory keeps the response assertions honest about
    # what the endpoint actually returns.
    session = Session(engine, expire_on_commit=False)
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


def make_hr(db: Session, username: str, role: HRRole) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.add(
        ExamTemplate(
            name=f"{username} template",
            created_by_hr_user_id=user.id,
        )
    )
    db.commit()
    return user


def make_technical(db: Session, username: str = "tech.user", password: str = PASSWORD) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(password),
        first_name="Technical User",
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name="Technical User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def technical_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def payload(**overrides) -> dict:
    data = {
        "name": "20261201",
        "exam_template_id": 1,
        "duration_minutes": 25,
        "available_from": AVAILABLE_FROM,
        "available_until": AVAILABLE_UNTIL,
    }
    data.update(overrides)
    return data


def exam_count(db: Session) -> int:
    return len(list(db.scalars(select(Exam))))


def stored_exams(db: Session) -> list[Exam]:
    # A fresh read of persisted state, not the identity map of the request.
    db.expire_all()
    return list(db.scalars(select(Exam).order_by(Exam.id)))


def hr_actor(db: Session, role: HRRole = HRRole.HR) -> tuple[HRUser, dict[str, str]]:
    user = make_hr(db, "actor", role)
    return user, auth_header(db, user)


# --- Successful creation ---------------------------------------------------


def test_creates_an_exam_and_returns_201(client, db) -> None:
    actor, headers = hr_actor(db)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 201
    body = response.json()
    assert isinstance(body["id"], int)
    assert body["name"] == "20261201"
    assert body["exam_template_id"] == 1
    assert body["duration_minutes"] == 25
    assert body["status"] == "Created"
    # Both timestamps are returned, and both are timezone-aware.
    assert datetime.fromisoformat(body["available_from"]).tzinfo is not None
    assert datetime.fromisoformat(body["available_until"]).tzinfo is not None
    assert exam_count(db) == 1


def test_created_exam_is_persisted_with_the_authenticated_creator(client, db) -> None:
    actor, headers = hr_actor(db, HRRole.HR_ADMIN)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 201
    persisted = stored_exams(db)
    assert len(persisted) == 1
    assert persisted[0].id == response.json()["id"]
    assert persisted[0].created_by_hr_user_id == actor.id
    assert persisted[0].exam_template_id == 1
    assert persisted[0].status is ExamStatus.CREATED


def test_creator_comes_from_the_actor_not_the_payload(client, db) -> None:
    actor, headers = hr_actor(db)
    other = make_hr(db, "other", HRRole.HR)

    response = client.post(
        URL, json=payload(created_by_hr_user_id=other.id), headers=headers
    )

    # The creator field is not part of the contract at all, so supplying it is a
    # rejected request rather than a silently ignored or honoured one.
    assert response.status_code == 422
    assert exam_count(db) == 0
    assert actor.id != other.id


def test_default_duration_is_25_when_omitted(client, db) -> None:
    _, headers = hr_actor(db)
    body = payload()
    body.pop("duration_minutes")

    response = client.post(URL, json=body, headers=headers)

    assert response.status_code == 201
    assert response.json()["duration_minutes"] == 25
    assert stored_exams(db)[0].duration_minutes == 25


@pytest.mark.parametrize("minutes", [20, 25])
def test_explicit_boundary_durations_are_accepted(client, db, minutes: int) -> None:
    _, headers = hr_actor(db)

    response = client.post(URL, json=payload(duration_minutes=minutes), headers=headers)

    assert response.status_code == 201
    assert response.json()["duration_minutes"] == minutes


def test_duplicate_names_receive_sequential_suffixes(client, db) -> None:
    _, headers = hr_actor(db)

    names = [
        client.post(URL, json=payload(name="20261201"), headers=headers).json()["name"]
        for _ in range(3)
    ]

    # The response carries the final persisted name, suffix included.
    assert names == ["20261201", "20261201 (2)", "20261201 (3)"]
    assert [exam.name for exam in stored_exams(db)] == names


def test_requested_name_is_normalized_in_the_response(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL, json=payload(name="  Internship   Exam  "), headers=headers
    )

    assert response.status_code == 201
    assert response.json()["name"] == "Internship Exam"


def test_supplied_timezone_offset_is_preserved(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL,
        json=payload(
            available_from="2026-12-01T09:00:00+03:30",
            available_until="2026-12-01T17:00:00+03:30",
        ),
        headers=headers,
    )

    assert response.status_code == 201
    assert datetime.fromisoformat(response.json()["available_from"]).utcoffset() == (
        timedelta(hours=3, minutes=30)
    )


# --- Request validation ----------------------------------------------------


@pytest.mark.parametrize("minutes", [19, 26])
def test_out_of_range_durations_are_rejected(client, db, minutes: int) -> None:
    _, headers = hr_actor(db)

    response = client.post(URL, json=payload(duration_minutes=minutes), headers=headers)

    assert response.status_code == 422
    assert exam_count(db) == 0


def test_reversed_availability_window_is_rejected(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL,
        json=payload(available_from=AVAILABLE_UNTIL, available_until=AVAILABLE_FROM),
        headers=headers,
    )

    assert response.status_code == 422
    assert exam_count(db) == 0


def test_equal_window_ends_are_rejected(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL,
        json=payload(available_from=AVAILABLE_FROM, available_until=AVAILABLE_FROM),
        headers=headers,
    )

    assert response.status_code == 422
    assert exam_count(db) == 0


@pytest.mark.parametrize(
    "field", ["available_from", "available_until"]
)
def test_naive_timestamps_are_rejected(client, db, field: str) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL, json=payload(**{field: "2026-12-01T09:00:00"}), headers=headers
    )

    assert response.status_code == 422
    assert exam_count(db) == 0


def test_missing_name_is_rejected(client, db) -> None:
    _, headers = hr_actor(db)
    body = payload()
    body.pop("name")

    response = client.post(URL, json=body, headers=headers)

    assert response.status_code == 422
    assert exam_count(db) == 0


@pytest.mark.parametrize("name", ["", "   "])
def test_blank_name_is_rejected(client, db, name: str) -> None:
    _, headers = hr_actor(db)

    response = client.post(URL, json=payload(name=name), headers=headers)

    assert response.status_code == 422
    assert exam_count(db) == 0


def test_malformed_json_is_rejected(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL,
        content=b'{"name": "20261201", "duration_minutes": }',
        headers={**headers, "Content-Type": "application/json"},
    )

    assert response.status_code == 422
    assert exam_count(db) == 0


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "Published"),
        ("id", 1),
        ("created_by_hr_user_id", 1),
    ],
)
def test_client_cannot_set_system_managed_fields(client, db, field: str, value) -> None:
    _, headers = hr_actor(db)

    response = client.post(URL, json=payload(**{field: value}), headers=headers)

    # The creation contract forbids extras, so a system-managed field is a
    # rejected request rather than a silently ignored one.
    assert response.status_code == 422
    assert exam_count(db) == 0


# --- Authentication and authorization --------------------------------------


def test_missing_authorization_header_is_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR)

    response = client.post(URL, json=payload())

    assert response.status_code == 401
    assert exam_count(db) == 0


@pytest.mark.parametrize(
    "header",
    [
        "Bearer",
        "Bearer ",
        "Basic abc123",
        "Bearer malformed.token",
        "Bearer two tokens",
        "token-without-scheme",
    ],
)
def test_malformed_authorization_header_is_rejected(client, db, header: str) -> None:
    make_hr(db, "actor", HRRole.HR)

    response = client.post(URL, json=payload(), headers={"Authorization": header})

    assert response.status_code == 401
    assert exam_count(db) == 0


def test_unknown_token_is_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR)

    response = client.post(
        URL, json=payload(), headers={"Authorization": "Bearer unknown-token-value"}
    )

    assert response.status_code == 401
    assert exam_count(db) == 0


def test_expired_session_is_rejected(client, db) -> None:
    actor = make_hr(db, "actor", HRRole.HR)
    issued = issue_session(db, actor.id, lifetime_seconds=1)
    issued.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()

    response = client.post(
        URL,
        json=payload(),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )

    assert response.status_code == 401
    assert exam_count(db) == 0


def test_revoked_session_is_rejected(client, db) -> None:
    actor = make_hr(db, "actor", HRRole.HR)
    issued = issue_session(db, actor.id)
    issued.session.revoked_at = datetime.now(timezone.utc)
    db.commit()

    response = client.post(
        URL,
        json=payload(),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )

    assert response.status_code == 401
    assert exam_count(db) == 0


def test_technical_support_cannot_create_an_exam(client, db) -> None:
    technical = make_technical(db, "tech.only")

    response = client.post(URL, json=payload(), headers=technical_header(db, technical))

    # Technical Support is a staff identity type, not an HR role, so the HR
    # authentication dependency rejects it before the handler runs.
    assert response.status_code == 401
    assert exam_count(db) == 0


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_create_an_exam(client, db, role: HRRole) -> None:
    actor, headers = hr_actor(db, role)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 201
    persisted = stored_exams(db)
    assert len(persisted) == 1
    assert persisted[0].created_by_hr_user_id == actor.id


def test_hr_can_use_another_hr_users_template_under_existing_access_rules(client, db) -> None:
    _, headers = hr_actor(db)
    other_owner = make_hr(db, "other-owner", HRRole.HR)
    other_template = db.scalar(
        select(ExamTemplate).where(ExamTemplate.created_by_hr_user_id == other_owner.id)
    )

    response = client.post(
        URL,
        json=payload(exam_template_id=other_template.id),
        headers=headers,
    )

    assert response.status_code == 201
    assert stored_exams(db)[0].exam_template_id == other_template.id


def test_nonexistent_template_returns_not_found(client, db) -> None:
    _, headers = hr_actor(db)

    response = client.post(
        URL,
        json=payload(exam_template_id=999),
        headers=headers,
    )

    assert response.status_code == 404
    assert exam_count(db) == 0


def test_missing_template_id_is_rejected(client, db) -> None:
    _, headers = hr_actor(db)
    body = payload()
    body.pop("exam_template_id")

    response = client.post(URL, json=body, headers=headers)

    assert response.status_code == 422
    assert exam_count(db) == 0


# --- Failure handling ------------------------------------------------------


def test_name_conflict_returns_409_and_persists_nothing(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)

    def raise_conflict(*_args, **_kwargs):
        raise ExamNameConflictError("Unable to allocate an available name")

    monkeypatch.setattr(exams_module, "create_exam", raise_conflict)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 409
    assert response.json() == {"detail": "Conflict"}
    assert exam_count(db) == 0


def test_name_conflict_rolls_back_the_session(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)
    rollbacks: list[int] = []

    def raise_conflict(*_args, **_kwargs):
        # The service does not roll back for this exception, so the route must.
        raise ExamNameConflictError("Unable to allocate an available name")

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(exams_module, "create_exam", raise_conflict)
    monkeypatch.setattr(db, "rollback", record_rollback)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 409
    assert rollbacks, "the 409 path must roll back the session"


def test_integrity_error_returns_500_and_persists_nothing(
    client, db, monkeypatch
) -> None:
    _, headers = hr_actor(db)

    def raise_integrity_error(*_args, **_kwargs):
        raise IntegrityError("INSERT INTO exams", {}, Exception("constraint"))

    monkeypatch.setattr(exams_module, "create_exam", raise_integrity_error)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be created"}
    assert exam_count(db) == 0


def test_integrity_error_response_leaks_no_database_detail(
    client, db, monkeypatch
) -> None:
    _, headers = hr_actor(db)

    def raise_integrity_error(*_args, **_kwargs):
        raise IntegrityError(
            "INSERT INTO exams (name) VALUES ('secret-name')",
            {"name": "secret-name"},
            Exception("UNIQUE constraint failed: exams.name"),
        )

    monkeypatch.setattr(exams_module, "create_exam", raise_integrity_error)

    response = client.post(URL, json=payload(), headers=headers)

    rendered = response.text.lower()
    for leaked in ("insert", "exams", "unique", "constraint", "traceback", "sql"):
        assert leaked not in rendered


def test_persistence_failure_rolls_back_the_session(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)
    rollbacks: list[int] = []

    def raise_integrity_error(*_args, **_kwargs):
        raise IntegrityError("INSERT INTO exams", {}, Exception("constraint"))

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(exams_module, "create_exam", raise_integrity_error)
    monkeypatch.setattr(db, "rollback", record_rollback)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 500
    assert rollbacks, "the 500 path must roll back the session"


def test_unexpected_database_error_returns_500(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)

    def raise_database_error(*_args, **_kwargs):
        raise OperationalError("SELECT 1", {}, Exception("connection lost"))

    from sqlalchemy.exc import OperationalError

    monkeypatch.setattr(exams_module, "create_exam", raise_database_error)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be created"}
    assert exam_count(db) == 0


def test_constraint_failure_is_not_reported_as_a_validation_error(
    client, db, monkeypatch
) -> None:
    _, headers = hr_actor(db)

    def raise_integrity_error(*_args, **_kwargs):
        raise IntegrityError("INSERT INTO exams", {}, Exception("constraint"))

    monkeypatch.setattr(exams_module, "create_exam", raise_integrity_error)

    response = client.post(URL, json=payload(), headers=headers)

    # A database constraint failure is a server-side outcome, never a 422.
    assert response.status_code != 422
    assert response.status_code == 500


def test_unexpected_exception_rolls_back_and_propagates(client, db, monkeypatch) -> None:
    """An unexpected failure is rolled back and re-raised, never translated.

    The route maps only the two failures it understands. Anything else is a
    defect, so the original exception must reach the caller unchanged rather
    than being turned into an HTTP response, and the session must not be left
    holding a failed unit of work.
    """

    _, headers = hr_actor(db)
    rollbacks: list[int] = []

    class UnexpectedServiceFailure(RuntimeError):
        """A failure the route has no mapping for."""

    def raise_unexpected(*_args, **_kwargs):
        raise UnexpectedServiceFailure("service exploded")

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(exams_module, "create_exam", raise_unexpected)
    monkeypatch.setattr(db, "rollback", record_rollback)

    # The exception propagates out of the request instead of becoming a 4xx/5xx
    # response, and it is the same exception object the service raised.
    with pytest.raises(UnexpectedServiceFailure) as raised:
        client.post(URL, json=payload(), headers=headers)

    assert str(raised.value) == "service exploded"
    assert rollbacks, "the unexpected-exception path must roll back the session"
    assert exam_count(db) == 0


def test_route_commits_a_successful_creation(client, db, monkeypatch) -> None:
    """The route owns the commit, and it commits exactly once.

    A rollback would be indistinguishable here: the whole test shares one
    connection, so the service's savepoint release already makes the row visible
    to this session. What is observable is whether ``commit`` was called at all,
    which is the ownership contract the route is responsible for.
    """

    _, headers = hr_actor(db)
    commits: list[int] = []
    real_commit = db.commit

    def record_commit() -> None:
        commits.append(1)
        real_commit()

    monkeypatch.setattr(db, "commit", record_commit)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 201
    assert len(commits) == 1


def test_route_does_not_commit_a_failed_creation(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)
    commits: list[int] = []

    def raise_conflict(*_args, **_kwargs):
        raise ExamNameConflictError("Unable to allocate an available name")

    real_commit = db.commit

    def record_commit() -> None:
        commits.append(1)
        real_commit()

    monkeypatch.setattr(exams_module, "create_exam", raise_conflict)
    monkeypatch.setattr(db, "commit", record_commit)

    response = client.post(URL, json=payload(), headers=headers)

    assert response.status_code == 409
    assert commits == []


def test_failed_creation_leaves_the_endpoint_usable(client, db, monkeypatch) -> None:
    _, headers = hr_actor(db)

    def raise_conflict(*_args, **_kwargs):
        raise ExamNameConflictError("Unable to allocate an available name")

    monkeypatch.setattr(exams_module, "create_exam", raise_conflict)
    failed = client.post(URL, json=payload(), headers=headers)
    monkeypatch.undo()

    succeeded = client.post(URL, json=payload(), headers=headers)

    assert failed.status_code == 409
    assert succeeded.status_code == 201
    assert exam_count(db) == 1


# --- Route registration ----------------------------------------------------


def test_exam_creation_route_is_registered_once() -> None:
    routes = [
        route
        for route in app.routes
        if getattr(route, "path", None) == URL
        and "POST" in getattr(route, "methods", set())
    ]

    assert len(routes) == 1
    assert "POST" in routes[0].methods
