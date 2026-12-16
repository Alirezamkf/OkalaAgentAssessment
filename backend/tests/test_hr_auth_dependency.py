"""Focused authenticated-HR dependency tests (Issue #82)."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.core.password import hash_password
from app.database.connection import get_db
from app.models.user import User
from app.domain.hr_roles import HRRole
from app.services.hr_authentication import authenticate_hr
from app.schemas.staff_auth import StaffLoginRequest
from app.services.user_session import issue_session


PASSWORD = "a-very-strong-password"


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
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "role VARCHAR(32), is_system_account BOOLEAN NOT NULL DEFAULT 0)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    app = FastAPI()

    @app.get("/protected")
    def protected(identity=Depends(get_authenticated_hr)):
        return {"user_id": identity.hr_user.id, "role": identity.role.value}

    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def make_hr(db, role=HRRole.HR):
    user = User(
        id=1,
        username="hr.user",
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.flush()
    return user


def login_token(db):
    response = authenticate_hr(
        db,
        StaffLoginRequest(
            username="hr.user",
            password=PASSWORD,
        ),
    )
    return response.session.session_token


def test_failure_paths_raise_distinct_exception_instances(db):
    from app.api.dependencies import hr_auth

    assert not hasattr(hr_auth, "_UNAUTHORIZED")

    def captured_error(header):
        try:
            hr_auth.get_authenticated_hr(authorization=header, db=db)
        except HTTPException as error:
            return error
        raise AssertionError("expected HTTPException")

    missing = captured_error(None)
    malformed = captured_error("Basic abc")
    unknown = captured_error("Bearer unknown-token-value")
    errors = [missing, malformed, unknown]

    assert len({id(error) for error in errors}) == len(errors)
    # Each exception carries only its own traceback; none is a shared object
    # accumulating frames from earlier failures.
    assert len({id(error.__traceback__) for error in errors}) == len(errors)
    for error in errors:
        assert error.status_code == 401
        assert error.detail == "Invalid authentication credentials"
        assert error.headers == {"WWW-Authenticate": "Bearer"}


def test_missing_authorization_header_is_401(client):
    assert client.get("/protected").status_code == 401


def test_missing_hr_session_returns_401_before_telegram_redis_access(db):
    from app.api.v1.telegram_linking import router
    from app.database.connection import get_db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as api:
        response = api.post("/api/v1/telegram/confirm", json={"code": "000000"})
    assert response.status_code == 401


@pytest.mark.parametrize(
    "header",
    ["Basic abc", "Bearer", "bearer  two words", "Token abc", "Bearer bad!token"],
)
def test_malformed_bearer_header_is_401(client, header):
    assert client.get("/protected", headers={"Authorization": header}).status_code == 401


def test_unknown_token_is_401(client):
    response = client.get(
        "/protected", headers={"Authorization": "Bearer unknown-token-value"}
    )
    assert response.status_code == 401


def test_valid_session_returns_trusted_identity_and_role(client, db):
    make_hr(db, role=HRRole.HR_MANAGEMENT)
    token = login_token(db)
    response = client.get("/protected", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == {"user_id": 1, "role": "HRManagement"}


def test_expired_token_is_401(client, db):
    user = make_hr(db)
    issued = issue_session(db, user.id, lifetime_seconds=900)
    issued.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()
    response = client.get(
        "/protected", headers={"Authorization": f"Bearer {issued.raw_token}"}
    )
    assert response.status_code == 401


def test_revoked_token_is_401(client, db):
    user = make_hr(db)
    issued = issue_session(db, user.id, lifetime_seconds=900)
    issued.session.revoked_at = datetime.now(timezone.utc)
    db.flush()
    response = client.get(
        "/protected", headers={"Authorization": f"Bearer {issued.raw_token}"}
    )
    assert response.status_code == 401


def test_missing_role_fails_closed(client, db):
    user = make_hr(db)
    user.role = None
    db.flush()
    issued = issue_session(db, user.id, lifetime_seconds=900)
    response = client.get(
        "/protected", headers={"Authorization": f"Bearer {issued.raw_token}"}
    )
    assert response.status_code == 401


def test_client_cannot_override_role_via_headers(client, db):
    make_hr(db, role=HRRole.HR)
    token = login_token(db)
    response = client.get(
        "/protected",
        headers={
            "Authorization": f"Bearer {token}",
            "X-Role": "HRManagement",
            "X-Identity-Type": "HRManagement",
        },
    )
    assert response.status_code == 200
    assert response.json()["role"] == "HR"
