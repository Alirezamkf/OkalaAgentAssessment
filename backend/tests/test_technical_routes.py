"""Focused Technical Team route boundary tests (Issue #250).

These tests exercise the real application router and assert that the Technical
Team surface exposes only operational health information and that no public
registration or sensitive-data route exists.
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password
from app.database.connection import get_db
from app.main import app
from app.models.technical_user import TechnicalUser
from app.services.technical_session import issue_session


PASSWORD = "a-very-strong-password"

# Categories Technical Team must never reach through this surface.
FORBIDDEN_PATH_FRAGMENTS = (
    "candidate",
    "exam",
    "question",
    "answer",
    "recording",
    "report",
    "export",
    "decision",
    "hr",
    "role",
    "user",
)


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
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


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


def auth_header(db: Session, user: TechnicalUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def test_technical_routes_require_authentication(client) -> None:
    assert client.get("/api/v1/technical/health").status_code == 401
    assert client.get("/api/v1/technical/diagnostics").status_code == 401


def test_technical_health_returns_only_operational_fields(client, db) -> None:
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "service": "backend"}


def test_technical_diagnostics_is_bounded_and_non_sensitive(client, db) -> None:
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/diagnostics", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    assert response.json() == {
        "service": "backend",
        "status": "healthy",
        "diagnostics_scope": "operational",
    }


def test_technical_surface_exposes_no_sensitive_routes(client, db) -> None:
    """No Technical Team route name references a forbidden data category."""

    technical_paths = [
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/v1/technical")
    ]
    assert technical_paths

    for path in technical_paths:
        remainder = path.removeprefix("/api/v1/technical").strip("/").lower()
        for fragment in FORBIDDEN_PATH_FRAGMENTS:
            assert fragment not in remainder, f"{path} exposes {fragment}"


def test_no_public_technical_registration_route_exists() -> None:
    registration_paths = {
        route.path
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/v1/technical")
        and getattr(route, "methods", None)
        and "POST" in route.methods
    }
    assert registration_paths == set()


def test_technical_response_contains_no_secrets(client, db) -> None:
    user = make_technical(db)
    header = auth_header(db, user)

    body = client.get("/api/v1/technical/health", headers=header).text.lower()

    for forbidden in ("password", "hash", "token", "secret", "authorization"):
        assert forbidden not in body
