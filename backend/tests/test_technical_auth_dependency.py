"""Focused Technical Team API authorization tests (Issue #250)."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.dependencies.technical_auth import get_authenticated_technical
from app.core.password import hash_password
from app.database.connection import get_db
from app.models.hr_user import HRUser
from app.models.hr_user_role import HRRole, HRUserRole
from app.models.technical_user import TechnicalUser
from app.services.hr_session import issue_session as issue_hr_session
from app.services.technical_session import issue_session as issue_technical_session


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
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "hr_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, "
            "display_name VARCHAR(255) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "technical_user_id INTEGER NOT NULL, "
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

    @app.get("/technical/health")
    def technical_health(
        _identity=Depends(get_authenticated_technical),
    ) -> dict[str, str]:
        return {"status": "healthy", "service": "backend"}

    @app.get("/hr/only")
    def hr_only(_identity=Depends(get_authenticated_hr)) -> dict[str, str]:
        return {"scope": "hr"}

    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def make_technical(db: Session) -> TechnicalUser:
    user = TechnicalUser(
        username="tech.one",
        password_hash=hash_password(PASSWORD),
        display_name="Tech One",
        profile_image_reference=None,
    )
    db.add(user)
    db.commit()
    return user


def make_hr(db: Session) -> HRUser:
    user = HRUser(
        username="hr.one",
        password_hash=hash_password(PASSWORD),
        first_name="Hr",
        last_name="One",
        position="Recruiter",
        profile_image_reference=None,
    )
    db.add(user)
    db.flush()
    db.add(HRUserRole(hr_user_id=user.id, role=HRRole.HR))
    db.commit()
    return user


def technical_header(db: Session, user: TechnicalUser) -> dict[str, str]:
    issued = issue_technical_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def hr_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_hr_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def test_missing_header_is_401(client, db) -> None:
    assert client.get("/technical/health").status_code == 401


@pytest.mark.parametrize(
    "header",
    [
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
        {"Authorization": "Bearer bad token"},
        {"Authorization": "Bearer unknown-token"},
    ],
)
def test_invalid_headers_are_401(client, db, header) -> None:
    response = client.get("/technical/health", headers=header)
    assert response.status_code == 401
    assert response.json()["detail"] == "Invalid authentication credentials"


def test_authenticated_technical_can_access_operational_route(client, db) -> None:
    user = make_technical(db)

    response = client.get(
        "/technical/health", headers=technical_header(db, user)
    )

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "service": "backend"}


def test_hr_token_cannot_access_technical_route(client, db) -> None:
    user = make_hr(db)

    response = client.get("/technical/health", headers=hr_header(db, user))

    assert response.status_code == 401


def test_technical_token_cannot_access_hr_route(client, db) -> None:
    user = make_technical(db)

    response = client.get("/hr/only", headers=technical_header(db, user))

    assert response.status_code == 401


def test_expired_technical_token_is_401(client, db) -> None:
    user = make_technical(db)
    issued = issue_technical_session(db, user.id)
    issued.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()

    response = client.get(
        "/technical/health",
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )

    assert response.status_code == 401


def test_failure_responses_are_generic(client, db) -> None:
    missing = client.get("/technical/health")
    unknown = client.get(
        "/technical/health", headers={"Authorization": "Bearer unknown-token"}
    )

    assert missing.json() == unknown.json()
    assert "token" not in missing.text.lower()
    assert "password" not in missing.text.lower()
