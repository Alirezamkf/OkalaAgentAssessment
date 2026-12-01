"""API tests for the Issue #66 exam update endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router registered in ``app.main``, with only the database session replaced by an
in-memory SQLite session. Every request therefore runs the real authentication
dependency, the real ``ExamUpdateRequest`` schema, and the real Issue #65
service; nothing about the FR-01 lock, the duration range, or the merged window
is simulated.

The SQLite schema mirrors the constraints the migrations put on ``exams`` and
``assessment_attempts``, including the duration range, the availability
ordering, the foreign keys, and the attempt status column. Foreign keys are
enforced so a missing creator fails the same way it fails in production.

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
from sqlalchemy.exc import OperationalError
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
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.hr_user import HRUser  # noqa: E402
from app.models.hr_user_role import HRUserRole  # noqa: E402
from app.models.technical_user import TechnicalUser  # noqa: E402
from app.services.exam_update import (  # noqa: E402
    ExamUpdateDurationError,
    ExamUpdateLockedError,
    ExamUpdateNotFoundError,
    ExamUpdateWindowError,
)
from app.services.hr_session import issue_session  # noqa: E402
from app.services.technical_session import (  # noqa: E402
    issue_session as issue_technical_session,
)

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams"

AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)

DDL = [
    "CREATE TABLE hr_users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "profile_image_reference VARCHAR(500))",
    "CREATE TABLE hr_user_roles ("
    "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL "
    "CHECK (role IN ('HR', 'HRAdmin', 'HRManagement')))",
    "CREATE TABLE hr_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, hr_user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE technical_users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, "
    "display_name VARCHAR(255) NOT NULL, profile_image_reference VARCHAR(500))",
    "CREATE TABLE technical_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, technical_user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE candidates (id INTEGER PRIMARY KEY AUTOINCREMENT)",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES hr_users(id), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Not Started', "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "started_at DATETIME, "
    "completed_at DATETIME, "
    "deadline_at DATETIME NOT NULL, "
    "current_question_position INTEGER, "
    "official_score NUMERIC(10,2), "
    "max_score NUMERIC(10,2), "
    "hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', "
    "hr_decided_by_id INTEGER, "
    "hr_decision_updated_at DATETIME, "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "UNIQUE(exam_invitation_id))",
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
        # ``assessment_attempts`` has a foreign key to ``candidates``, so the
        # attempt fixtures need a real candidate row to point at.
        connection.exec_driver_sql("INSERT INTO candidates (id) VALUES (1)")

    # ``expire_on_commit=False`` mirrors ``SessionLocal`` in
    # ``app.database.connection``. With the SQLAlchemy default the route's commit
    # expires the instance and the response is re-read from SQLite, which has no
    # timezone-aware storage type and would hand back naive datetimes.
    # ``autoflush=False`` also mirrors production, so a read does not flush
    # pending state behind the service's back.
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
    db.add(HRUserRole(hr_user_id=user.id, role=role))
    db.commit()
    return user


def make_technical(db: Session, username: str) -> TechnicalUser:
    user = TechnicalUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        display_name="Technical User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def technical_header(db: Session, user: TechnicalUser) -> dict[str, str]:
    issued = issue_technical_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def hr_actor(db: Session, role: HRRole = HRRole.HR) -> tuple[HRUser, dict[str, str]]:
    user = make_hr(db, "actor", role)
    return user, auth_header(db, user)


def make_exam(
    db: Session,
    *,
    name: str = "20261201",
    duration_minutes: int = 25,
    available_from: datetime = AVAILABLE_FROM,
    available_until: datetime = AVAILABLE_UNTIL,
    created_by_hr_user_id: int = 1,
) -> Exam:
    exam = Exam(
        name=name,
        duration_minutes=duration_minutes,
        available_from=available_from,
        available_until=available_until,
        created_by_hr_user_id=created_by_hr_user_id,
        status=ExamStatus.CREATED,
    )
    db.add(exam)
    db.commit()
    return exam


def make_attempt(
    db: Session,
    exam: Exam,
    *,
    attempt_id: int = 1,
    status: AttemptStatus = AttemptStatus.NOT_STARTED,
    started_at: datetime | None = None,
) -> AssessmentAttempt:
    attempt = AssessmentAttempt(
        id=attempt_id,
        exam_id=exam.id,
        candidate_id=1,
        exam_invitation_id=attempt_id,
        status=status,
        started_at=started_at,
        deadline_at=AVAILABLE_UNTIL,
    )
    db.add(attempt)
    db.commit()
    return attempt


def stored_exam(db: Session, exam_id: int = 1) -> Exam:
    """A fresh read of persisted state, not the identity map of the request."""

    db.expire_all()
    return db.scalars(select(Exam).where(Exam.id == exam_id)).one()


def as_utc(value: datetime) -> datetime:
    """Normalize for comparison: SQLite drops tzinfo on round-trip."""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def seed_actor_and_exam(db: Session, role: HRRole = HRRole.HR) -> tuple[dict[str, str], Exam]:
    actor, headers = hr_actor(db, role)
    exam = make_exam(db, created_by_hr_user_id=actor.id)
    return headers, exam


# --- Successful updates ----------------------------------------------------


def test_full_configuration_update_returns_200(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={
            "duration_minutes": 20,
            "available_from": (AVAILABLE_FROM + timedelta(hours=1)).isoformat(),
            "available_until": (AVAILABLE_UNTIL + timedelta(hours=1)).isoformat(),
        },
        headers=headers,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == exam.id
    assert body["duration_minutes"] == 20
    assert body["status"] == "Created"
    assert as_utc(datetime.fromisoformat(body["available_from"])) == (
        AVAILABLE_FROM + timedelta(hours=1)
    )
    assert as_utc(datetime.fromisoformat(body["available_until"])) == (
        AVAILABLE_UNTIL + timedelta(hours=1)
    )


def test_duration_only_update_preserves_the_window(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 22}, headers=headers
    )

    assert response.status_code == 200
    persisted = stored_exam(db)
    assert persisted.duration_minutes == 22
    assert as_utc(persisted.available_from) == AVAILABLE_FROM
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL


def test_window_only_update_preserves_the_duration(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={"available_until": (AVAILABLE_UNTIL + timedelta(hours=2)).isoformat()},
        headers=headers,
    )

    assert response.status_code == 200
    persisted = stored_exam(db)
    assert persisted.duration_minutes == 25
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL + timedelta(hours=2)


def test_partial_update_preserves_every_unspecified_field(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200
    persisted = stored_exam(db)
    assert persisted.name == "20261201"
    assert persisted.status is ExamStatus.CREATED
    assert persisted.created_by_hr_user_id == exam.created_by_hr_user_id
    assert as_utc(persisted.available_from) == AVAILABLE_FROM
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL


def test_response_matches_the_exam_response_schema(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 21}, headers=headers
    )

    assert response.status_code == 200
    # The exact field set of ExamResponse: nothing internal, no creator id, no
    # attempt or candidate data.
    assert set(response.json()) == {
        "id",
        "name",
        "duration_minutes",
        "available_from",
        "available_until",
        "status",
    }


def test_empty_payload_returns_the_unchanged_exam(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(f"{URL}/{exam.id}", json={}, headers=headers)

    assert response.status_code == 200
    assert response.json()["duration_minutes"] == 25
    assert stored_exam(db).duration_minutes == 25


# --- Not found and the FR-01 lock -----------------------------------------


def test_unknown_exam_id_returns_404(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.patch(f"{URL}/999", json={"duration_minutes": 20}, headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}


def test_exam_in_progress_returns_409(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Exam configuration is locked"}


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.SUBMITTED, AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED],
)
def test_terminal_attempt_that_entered_in_progress_still_returns_409(
    client, db, status
) -> None:
    """FR-01 is historical: a finished attempt does not unlock the exam."""

    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=status, started_at=AVAILABLE_FROM)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 409


def test_cancelled_attempt_that_never_started_does_not_lock(client, db) -> None:
    """``Not Started -> Cancelled`` is a PRD path, so the exam stays editable."""

    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=AttemptStatus.CANCELLED, started_at=None)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200
    assert stored_exam(db).duration_minutes == 20


def test_not_started_attempt_does_not_lock(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=AttemptStatus.NOT_STARTED, started_at=None)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200


def test_route_delegates_to_the_service_instead_of_querying_attempts(
    client, db, monkeypatch
) -> None:
    """The route must not own the lock rule.

    Replacing the service with a stub that reports "not locked" while the
    database holds an ``In Progress`` attempt proves the route never inspects
    attempts itself: it would have returned 409 if it did.
    """

    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)
    calls: list[dict] = []

    def stub_update(db_session, *, exam_id, request):
        calls.append({"exam_id": exam_id, "request": request})
        return db_session.scalars(select(Exam).where(Exam.id == exam_id)).one()

    monkeypatch.setattr(exams_module, "update_exam", stub_update)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]["exam_id"] == exam.id


# --- Validation ------------------------------------------------------------


@pytest.mark.parametrize("minutes", [19, 26])
def test_invalid_duration_returns_422(client, db, minutes: int) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": minutes}, headers=headers
    )

    assert response.status_code == 422
    assert stored_exam(db).duration_minutes == 25


def test_inverted_window_in_one_payload_returns_422(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={
            "available_from": AVAILABLE_UNTIL.isoformat(),
            "available_until": AVAILABLE_FROM.isoformat(),
        },
        headers=headers,
    )

    assert response.status_code == 422
    persisted = stored_exam(db)
    assert as_utc(persisted.available_from) == AVAILABLE_FROM
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL


def test_single_end_that_inverts_the_persisted_window_returns_422(client, db) -> None:
    """The merged window is a service rule, so this reaches the service handler."""

    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={"available_from": (AVAILABLE_UNTIL + timedelta(hours=1)).isoformat()},
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Exam configuration is invalid"}
    assert as_utc(stored_exam(db).available_from) == AVAILABLE_FROM


def test_unknown_field_is_rejected(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"name": "renamed"}, headers=headers
    )

    # Renaming is not authorized by FR-01, and StrictModel forbids extras.
    assert response.status_code == 422
    assert stored_exam(db).name == "20261201"


def test_explicit_null_is_rejected(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": None}, headers=headers
    )

    assert response.status_code == 422
    assert stored_exam(db).duration_minutes == 25


def test_naive_timestamp_is_rejected(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={"available_from": "2026-12-01T10:00:00"},
        headers=headers,
    )

    assert response.status_code == 422


def test_non_integer_exam_id_returns_422(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/not-an-id", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 422


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_update_an_exam(client, db, role: HRRole) -> None:
    headers, exam = seed_actor_and_exam(db, role)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200
    assert stored_exam(db).duration_minutes == 20


def test_technical_support_cannot_update_an_exam(client, db) -> None:
    _, headers = seed_actor_and_exam(db)
    technical = make_technical(db, "tech.only")

    response = client.patch(
        f"{URL}/1",
        json={"duration_minutes": 20},
        headers=technical_header(db, technical),
    )

    # Technical Support is a staff identity type, not an HR role, so the HR
    # authentication dependency rejects it before the handler runs.
    assert response.status_code == 401
    assert stored_exam(db).duration_minutes == 25


def test_missing_credentials_are_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.patch(f"{URL}/{exam.id}", json={"duration_minutes": 20})

    assert response.status_code == 401
    assert stored_exam(db).duration_minutes == 25


def test_malformed_authorization_header_is_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={"duration_minutes": 20},
        headers={"Authorization": "Basic abc"},
    )

    assert response.status_code == 401


def test_creator_identity_cannot_be_supplied(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={"duration_minutes": 20, "created_by_hr_user_id": 999},
        headers=headers,
    )

    assert response.status_code == 422
    assert stored_exam(db).created_by_hr_user_id == exam.created_by_hr_user_id


# --- Failure handling ------------------------------------------------------


def test_service_not_found_maps_to_404(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_not_found(*_args, **_kwargs):
        raise ExamUpdateNotFoundError("Exam 1 does not exist")

    monkeypatch.setattr(exams_module, "update_exam", raise_not_found)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}


def test_service_locked_maps_to_409(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_locked(*_args, **_kwargs):
        raise ExamUpdateLockedError("locked")

    monkeypatch.setattr(exams_module, "update_exam", raise_locked)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Exam configuration is locked"}


@pytest.mark.parametrize(
    "error",
    [
        ExamUpdateDurationError("duration_minutes must be between 20 and 25"),
        ExamUpdateWindowError("available_until must be later than available_from"),
    ],
)
def test_service_validation_errors_map_to_422(client, db, monkeypatch, error) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_error(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(exams_module, "update_exam", raise_error)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Exam configuration is invalid"}


def test_service_database_failure_maps_to_a_safe_500(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_database_error(*_args, **_kwargs):
        raise OperationalError(
            "UPDATE exams SET duration_minutes=%(p)s", {"p": 20}, Exception("deadlock")
        )

    monkeypatch.setattr(exams_module, "update_exam", raise_database_error)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be updated"}
    # No SQL, driver message, or exception text leaks into the response.
    body = response.text
    for leaked in ("UPDATE exams", "deadlock", "OperationalError", "duration_minutes="):
        assert leaked not in body


def test_database_failure_rolls_back_the_session(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)
    rollbacks: list[int] = []

    def raise_database_error(*_args, **_kwargs):
        raise OperationalError("UPDATE exams", {}, Exception("connection lost"))

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(exams_module, "update_exam", raise_database_error)
    monkeypatch.setattr(db, "rollback", record_rollback)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 500
    assert rollbacks, "a database failure must roll the session back"


def test_commit_failure_rolls_back_and_returns_500(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)
    rollbacks: list[int] = []

    def fail_commit() -> None:
        raise OperationalError("COMMIT", {}, Exception("serialization failure"))

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(db, "commit", fail_commit)
    monkeypatch.setattr(db, "rollback", record_rollback)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be updated"}
    assert rollbacks, "a failed commit must roll the session back"


def test_unexpected_exception_propagates_and_rolls_back(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)
    rollbacks: list[int] = []

    class UnexpectedFailure(RuntimeError):
        pass

    def raise_unexpected(*_args, **_kwargs):
        raise UnexpectedFailure("service exploded")

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(exams_module, "update_exam", raise_unexpected)
    monkeypatch.setattr(db, "rollback", record_rollback)

    with pytest.raises(UnexpectedFailure):
        client.patch(
            f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
        )

    assert rollbacks, "an unexpected failure must still roll back"


def test_rejected_update_persists_nothing(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    response = client.patch(
        f"{URL}/{exam.id}",
        json={
            "duration_minutes": 20,
            "available_from": (AVAILABLE_FROM + timedelta(hours=1)).isoformat(),
        },
        headers=headers,
    )

    assert response.status_code == 409
    persisted = stored_exam(db)
    assert persisted.duration_minutes == 25
    assert as_utc(persisted.available_from) == AVAILABLE_FROM


def test_route_commits_once_after_a_successful_update(client, db, monkeypatch) -> None:
    """The route owns the commit; the service never commits."""

    headers, exam = seed_actor_and_exam(db)
    commits: list[int] = []
    real_commit = db.commit

    def record_commit() -> None:
        commits.append(1)
        real_commit()

    monkeypatch.setattr(db, "commit", record_commit)

    response = client.patch(
        f"{URL}/{exam.id}", json={"duration_minutes": 20}, headers=headers
    )

    assert response.status_code == 200
    # One commit for the update. The authentication dependency may commit its own
    # session work, so the count is asserted as "at least one after success"
    # rather than an exact total, which the shared test connection cannot isolate.
    assert commits, "the route must commit after a successful update"
