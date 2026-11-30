"""Focused shared staff login tests (Issue #83).

These exercise the real application route with an isolated SQLite database and
the existing #82/#250 services. They cover identity resolution, collisions,
context rules, generic failures, session isolation, and secret hygiene.
"""

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password
from app.database.connection import get_db
from app.main import app
from app.models.hr_session import HRSession
from app.models.hr_user import HRUser
from app.models.hr_user_role import HRRole, HRUserRole
from app.models.technical_session import TechnicalSession
from app.models.technical_user import TechnicalUser
from app.schemas.staff_auth import StaffLoginContext, StaffLoginRequest
from app.services.staff_login import authenticate_staff

PASSWORD = "a-very-strong-password"
LOGIN_PATH = "/api/v1/auth/staff-login"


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
        connection.exec_driver_sql(
            "CREATE TABLE hr_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE hr_user_roles ("
            "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL "
            "CHECK (role IN ('HR', 'HRAdmin', 'HRManagement')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE hr_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, hr_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, display_name VARCHAR(255) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, technical_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE staff_username_reservations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL, "
            "normalized_username VARCHAR(100) NOT NULL UNIQUE, "
            "owner VARCHAR(20) NOT NULL CHECK (owner IN ('HR', 'TECHNICAL_SUPPORT')), "
            "hr_user_id INTEGER, technical_user_id INTEGER)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def make_hr(
    db: Session,
    username: str = "hr.user",
    password: str = PASSWORD,
    role: HRRole = HRRole.HR,
) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(password),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    if role is not None:
        db.add(HRUserRole(hr_user_id=user.id, role=role))
    db.flush()
    return user


def make_technical(
    db: Session, username: str = "tech.user", password: str = PASSWORD
) -> TechnicalUser:
    user = TechnicalUser(
        username=username,
        password_hash=hash_password(password),
        display_name="Tech User",
    )
    db.add(user)
    db.flush()
    return user


def payload(
    username: str = "hr.user",
    password: str = PASSWORD,
    context: str = "HR_PORTAL",
) -> dict:
    return {"username": username, "password": password, "login_context": context}


def session_counts(db: Session) -> tuple[int, int]:
    return (
        len(list(db.scalars(select(HRSession)))),
        len(list(db.scalars(select(TechnicalSession)))),
    )


# 1-4: successful logins and trusted identities
def test_hr_login_returns_hr_identity_and_authoritative_role(client, db) -> None:
    make_hr(db, role=HRRole.HR_ADMIN)

    response = client.post(LOGIN_PATH, json=payload())

    assert response.status_code == 200
    body = response.json()
    assert body["identity"]["identity_type"] == "HR"
    assert body["identity"]["hr_role"] == "HRAdmin"
    assert body["identity"]["display_name"] == "Sara Ahmadi"
    assert body["session"]["token_type"] == "bearer"
    assert session_counts(db) == (1, 0)


def test_technical_login_returns_technical_identity_without_hr_role(client, db) -> None:
    make_technical(db)

    response = client.post(LOGIN_PATH, json=payload(username="tech.user"))

    assert response.status_code == 200
    body = response.json()
    assert body["identity"]["identity_type"] == "TECHNICAL_SUPPORT"
    assert "hr_role" not in body["identity"]
    assert body["identity"]["display_name"] == "Tech User"
    assert session_counts(db) == (0, 1)


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_hr_role_is_read_from_persisted_data(client, db, role) -> None:
    make_hr(db, role=role)

    body = client.post(LOGIN_PATH, json=payload()).json()

    assert body["identity"]["hr_role"] == role.value


# 5-8: generic failures
def test_invalid_hr_password_is_generic_401(client, db) -> None:
    make_hr(db)

    response = client.post(LOGIN_PATH, json=payload(password="wrong-password"))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_invalid_technical_password_is_generic_401(client, db) -> None:
    make_technical(db)

    response = client.post(
        LOGIN_PATH, json=payload(username="tech.user", password="wrong-password")
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_unknown_username_is_generic_401(client, db) -> None:
    response = client.post(LOGIN_PATH, json=payload(username="nobody"))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_all_failures_are_indistinguishable(client, db) -> None:
    make_hr(db)
    make_technical(db)

    unknown = client.post(LOGIN_PATH, json=payload(username="nobody"))
    wrong_hr = client.post(LOGIN_PATH, json=payload(password="wrong-password"))
    wrong_technical = client.post(
        LOGIN_PATH, json=payload(username="tech.user", password="wrong-password")
    )

    assert unknown.status_code == wrong_hr.status_code == wrong_technical.status_code == 401
    assert unknown.json() == wrong_hr.json() == wrong_technical.json()


# 9-10: malformed and unauthorized request fields
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"username": "hr.user"},
        {"username": "", "password": PASSWORD, "login_context": "HR_PORTAL"},
        {"username": "hr.user", "password": "", "login_context": "HR_PORTAL"},
        {"username": "hr.user", "password": PASSWORD, "login_context": "HR"},
        {"username": "hr.user", "password": PASSWORD, "login_context": None},
        {"username": "hr.user", "password": PASSWORD},
    ],
)
def test_malformed_requests_are_rejected_safely(client, db, body) -> None:
    response = client.post(LOGIN_PATH, json=body)

    assert response.status_code == 422
    assert session_counts(db) == (0, 0)


@pytest.mark.parametrize(
    "extra",
    [
        {"identity_type": "HR"},
        {"hr_role": "HRManagement"},
        {"identity": {"identity_type": "HR", "hr_role": "HRManagement"}},
        {"account_source": "hr_users"},
        {"trusted_destination": "HR_MANAGEMENT_PORTAL"},
    ],
)
def test_client_supplied_identity_or_role_fields_are_rejected(client, db, extra) -> None:
    make_hr(db)

    response = client.post(LOGIN_PATH, json={**payload(), **extra})

    assert response.status_code == 422
    assert session_counts(db) == (0, 0)


# 11-12: collision policy
def test_hr_identity_takes_precedence_on_username_collision(client, db) -> None:
    make_hr(db, username="shared.name", role=HRRole.HR)
    make_technical(db, username="shared.name", password="technical-password")

    response = client.post(LOGIN_PATH, json=payload(username="shared.name"))

    assert response.status_code == 200
    assert response.json()["identity"]["identity_type"] == "HR"
    assert response.json()["identity"]["hr_role"] == "HR"
    assert session_counts(db) == (1, 0)


def test_wrong_hr_password_does_not_fall_back_to_technical(client, db) -> None:
    make_hr(db, username="shared.name", password="hr-password")
    make_technical(db, username="shared.name", password="technical-password")

    response = client.post(
        LOGIN_PATH,
        json=payload(username="shared.name", password="technical-password"),
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}
    assert session_counts(db) == (0, 0)


# 13-15: context rules
def test_technical_support_cannot_use_hr_management_context(client, db) -> None:
    make_technical(db)

    response = client.post(
        LOGIN_PATH,
        json=payload(username="tech.user", context="HR_MANAGEMENT_PORTAL"),
    )

    assert response.status_code == 401
    assert session_counts(db) == (0, 0)


def test_technical_support_can_use_hr_portal(client, db) -> None:
    make_technical(db)

    response = client.post(LOGIN_PATH, json=payload(username="tech.user"))

    assert response.status_code == 200
    assert response.json()["identity"]["identity_type"] == "TECHNICAL_SUPPORT"


@pytest.mark.parametrize(
    "role,expected",
    [
        (HRRole.HR, 401),
        (HRRole.HR_ADMIN, 200),
        (HRRole.HR_MANAGEMENT, 200),
    ],
)
def test_hr_management_context_follows_issue245_role_matrix(
    client, db, role, expected
) -> None:
    make_hr(db, role=role)

    response = client.post(
        LOGIN_PATH, json=payload(context="HR_MANAGEMENT_PORTAL")
    )

    assert response.status_code == expected
    assert session_counts(db) == (1 if expected == 200 else 0, 0)


def test_context_cannot_change_resolved_role(client, db) -> None:
    make_hr(db, role=HRRole.HR)

    response = client.post(
        LOGIN_PATH, json=payload(context="HR_MANAGEMENT_PORTAL")
    )

    assert response.status_code == 401


# 16-17: no session/secret leakage
def test_failed_authentication_leaves_no_session(client, db) -> None:
    make_hr(db)
    make_technical(db)

    client.post(LOGIN_PATH, json=payload(username="nobody"))
    client.post(LOGIN_PATH, json=payload(password="wrong-password"))
    client.post(
        LOGIN_PATH,
        json=payload(username="tech.user", context="HR_MANAGEMENT_PORTAL"),
    )

    assert session_counts(db) == (0, 0)


def test_no_credentials_or_tokens_in_logs_or_errors(client, db, caplog) -> None:
    make_hr(db)
    make_technical(db)

    with caplog.at_level(logging.DEBUG):
        success = client.post(LOGIN_PATH, json=payload())
        failure = client.post(LOGIN_PATH, json=payload(password="wrong-password"))

    # Only the framework's own request log is checked here; the successful
    # response body necessarily contains the opaque token for the client.
    output = caplog.text + failure.text
    assert PASSWORD not in output
    assert "wrong-password" not in output
    assert "password_hash" not in output
    assert success.json()["session"]["session_token"] not in caplog.text


# 18-20: isolation and regressions
def test_candidate_routes_are_unchanged(client) -> None:
    paths = {
        route.path for route in app.routes if getattr(route, "path", "").startswith("/api/v1/candidates")
    }
    assert paths
    assert not any("staff" in path.lower() or "auth" in path.lower() for path in paths)


def test_hr_token_cannot_access_technical_route(client, db) -> None:
    make_hr(db)
    token = client.post(LOGIN_PATH, json=payload()).json()["session"]["session_token"]

    response = client.get(
        "/api/v1/technical/health", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 401


def test_technical_token_cannot_access_hr_dependency(client, db) -> None:
    from fastapi import Depends, FastAPI
    from app.api.dependencies.hr_auth import get_authenticated_hr

    make_technical(db)
    token = client.post(
        LOGIN_PATH, json=payload(username="tech.user")
    ).json()["session"]["session_token"]

    isolated = FastAPI()

    @isolated.get("/hr-only")
    def hr_only(identity=Depends(get_authenticated_hr)):
        return {"role": identity.role.value}

    isolated.dependency_overrides[get_db] = lambda: db
    response = TestClient(isolated).get(
        "/hr-only", headers={"Authorization": f"Bearer {token}"}
    )

    assert response.status_code == 401


def test_service_delegates_to_existing_services(client, db) -> None:
    """The service uses persisted state and returns the established response."""

    make_hr(db, role=HRRole.HR_MANAGEMENT)
    response = authenticate_staff(db, StaffLoginRequest(**payload()))

    assert response.identity.hr_role is HRRole.HR_MANAGEMENT
    assert db.scalar(text("SELECT COUNT(*) FROM hr_sessions")) == 1
