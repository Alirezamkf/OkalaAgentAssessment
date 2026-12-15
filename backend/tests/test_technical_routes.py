"""Focused Technical Team route boundary tests (Issue #250).

These tests exercise the real application router and assert that the Technical
Team surface exposes only operational health information and that no public
registration or sensitive-data route exists.

The health probes are exercised against real seams: a real SQLite engine for
the database check, a real ``httpx`` transport for the Agent Service check, and
the real ``collect_health`` aggregation for the overall status.
"""

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.technical import get_health_engine
from app.core.password import hash_password
from app.database.connection import get_db
from app.integrations.agents.agent_client import AgentServiceClient
from app.main import app
from app.models.user import User
from app.services.technical_health import (
    check_agent_connection,
    check_agent_service,
    check_database,
    collect_health,
    overall_status,
)
from app.services.user_session import issue_session


PASSWORD = "a-very-strong-password"
SHARED_SECRET = "technical-health-test-shared-key-32-bytes"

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
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "role VARCHAR(32), is_system_account BOOLEAN NOT NULL DEFAULT 0)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, "
            "expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def health_engine():
    """A real engine the database probe can connect to successfully."""

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def agent_client():
    """A real AgentServiceClient whose transport answers ``GET /health``."""

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/health"
        return httpx.Response(200, json={"status": "healthy", "service": "agent"})

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )
    app.state.agent_service_client = client
    try:
        yield client
    finally:
        app.state.agent_service_client = None


@pytest.fixture
def client(db, health_engine, agent_client, monkeypatch):
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_health_engine] = lambda: health_engine
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def make_technical(db: Session, username: str = "tech.user", password: str = PASSWORD) -> User:
    user = User(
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


def auth_header(db: Session, user: User) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def test_technical_routes_require_authentication(client) -> None:
    assert client.get("/api/v1/technical/health").status_code == 401
    assert client.get("/api/v1/technical/diagnostics").status_code == 401


def test_technical_health_reports_every_service_when_all_are_healthy(client, db) -> None:
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "healthy"
    assert body["service"] == "backend"
    assert body["checked_at"]
    assert body["duration_ms"] >= 0
    assert set(body["services"]) == {
        "backend",
        "postgresql",
        "agent_service",
        "agent_connection",
    }
    for name in ("backend", "postgresql", "agent_service", "agent_connection"):
        assert body["services"][name]["status"] == "healthy"
        assert body["services"][name]["detail"] is None
    # Every dependency probe reports a measured latency.
    for name in ("postgresql", "agent_service", "agent_connection"):
        assert body["services"][name]["latency_ms"] >= 0


def test_technical_diagnostics_is_bounded_and_non_sensitive(client, db) -> None:
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/diagnostics", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["service"] == "backend"
    assert body["status"] == "healthy"
    assert body["diagnostics_scope"] == "operational"
    assert body["checked_at"]
    assert body["duration_ms"] >= 0
    assert set(body["services"]) == {
        "backend",
        "postgresql",
        "agent_service",
        "agent_connection",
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


# --- live probe behaviour -------------------------------------------------


def test_database_probe_reports_healthy_on_a_live_connection(health_engine) -> None:
    outcome = asyncio.run(check_database(health_engine, 3.0))

    assert outcome.status == "healthy"
    assert outcome.detail is None
    assert outcome.latency_ms is not None and outcome.latency_ms >= 0


class FailingEngine:
    """An engine whose connect() fails, as a refused or dead server would."""

    def connect(self):
        raise RuntimeError("could not connect to server at db.internal:5432")


def test_database_probe_reports_unhealthy_when_connection_fails() -> None:
    """A refused connection must surface as an unhealthy database probe."""

    outcome = asyncio.run(check_database(FailingEngine(), 3.0))

    assert outcome.status == "unhealthy"
    assert outcome.detail == "database_unavailable"


def test_database_probe_reports_unhealthy_when_connection_string_is_unreachable() -> None:
    """A PostgreSQL URL pointing at a closed port must fail, not hang."""

    engine = create_engine(
        "postgresql+psycopg://okala:okala@127.0.0.1:1/okala_assessment",
        connect_args={"connect_timeout": 1},
    )
    try:
        outcome = asyncio.run(check_database(engine, 2.0))
    finally:
        engine.dispose()

    assert outcome.status == "unhealthy"
    assert outcome.detail in {"database_unavailable", "database_timeout"}


def test_database_probe_reports_timeout_when_the_probe_exceeds_its_bound() -> None:
    """A probe that outlives the bound is reported as a timeout, not left open."""

    class SlowEngine:
        def connect(self):
            time.sleep(1.0)
            raise RuntimeError("never reached within the bound")

    outcome = asyncio.run(check_database(SlowEngine(), 0.05))

    assert outcome.status == "unhealthy"
    assert outcome.detail == "database_timeout"


def test_agent_probe_reports_healthy_when_agent_answers_its_health_endpoint() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/health"
        return httpx.Response(200, json={"status": "healthy", "service": "agent"})

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 3.0)

    outcome = asyncio.run(run())

    assert outcome.status == "healthy"
    assert outcome.detail is None
    assert outcome.latency_ms is not None and outcome.latency_ms >= 0


def test_agent_probe_reports_timeout_when_agent_does_not_answer() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("agent did not answer", request=request)

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 0.5)

    outcome = asyncio.run(run())

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_timeout"


def test_agent_probe_reports_unavailable_when_agent_is_unreachable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 3.0)

    outcome = asyncio.run(run())

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_unavailable"


def test_agent_probe_reports_unhealthy_when_agent_reports_not_healthy() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "unhealthy", "service": "agent"})

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 3.0)

    outcome = asyncio.run(run())

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_not_healthy"


def test_agent_probe_reports_unhealthy_when_agent_returns_unexpected_status() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"status": "healthy", "service": "agent"})

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 3.0)

    outcome = asyncio.run(run())

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_unexpected_status"


def test_agent_probe_reports_unhealthy_when_agent_returns_invalid_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "healthy", "service": "other"})

    client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )

    async def run():
        async with client:
            return await check_agent_service(client, 3.0)

    outcome = asyncio.run(run())

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_invalid_response"


def test_agent_connection_is_degraded_when_backend_has_no_credential(monkeypatch) -> None:
    """Agent is up, but Backend cannot call protected workflows: degraded."""

    monkeypatch.delenv("AGENT_SERVICE_SHARED_SECRET", raising=False)
    from app.services.technical_health import ProbeOutcome

    outcome = check_agent_connection(
        ProbeOutcome(status="healthy", latency_ms=1.0, detail=None)
    )

    assert outcome.status == "degraded"
    assert outcome.detail == "agent_auth_not_configured"


def test_agent_connection_follows_agent_when_agent_is_down(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)
    from app.services.technical_health import ProbeOutcome

    outcome = check_agent_connection(
        ProbeOutcome(status="unhealthy", latency_ms=1.0, detail="agent_unavailable")
    )

    assert outcome.status == "unhealthy"
    assert outcome.detail == "agent_unavailable"


def test_overall_status_aggregates_unhealthy_over_degraded() -> None:
    from app.schemas.technical import ServiceHealth, TechnicalServiceHealth

    def services(backend, postgresql, agent, connection):
        return TechnicalServiceHealth(
            backend=ServiceHealth(status=backend),
            postgresql=ServiceHealth(status=postgresql),
            agent_service=ServiceHealth(status=agent),
            agent_connection=ServiceHealth(status=connection),
        )

    assert overall_status(services("healthy", "healthy", "healthy", "healthy")) == "healthy"
    assert overall_status(services("healthy", "healthy", "healthy", "degraded")) == "degraded"
    assert overall_status(services("healthy", "degraded", "healthy", "healthy")) == "degraded"
    assert overall_status(services("healthy", "unhealthy", "healthy", "healthy")) == "unhealthy"
    assert overall_status(services("healthy", "healthy", "unhealthy", "unhealthy")) == "unhealthy"
    assert overall_status(services("healthy", "degraded", "unhealthy", "degraded")) == "unhealthy"


def test_backend_is_not_reported_healthy_when_agent_is_unavailable(
    client, db, health_engine, monkeypatch
) -> None:
    """The whole Backend must not read healthy while Agent Service is down."""

    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    app.state.agent_service_client = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unhealthy"
    assert body["services"]["agent_service"]["status"] == "unhealthy"
    assert body["services"]["agent_connection"]["status"] == "unhealthy"
    assert body["services"]["postgresql"]["status"] == "healthy"
    assert body["services"]["backend"]["status"] == "healthy"


def test_backend_is_not_reported_healthy_when_postgresql_is_down(
    client, db, agent_client, monkeypatch
) -> None:
    """A failed database probe must surface as an unhealthy overall status."""

    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)
    app.dependency_overrides[get_health_engine] = lambda: FailingEngine()
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unhealthy"
    assert body["services"]["postgresql"]["status"] == "unhealthy"
    assert body["services"]["postgresql"]["detail"] == "database_unavailable"
    assert body["services"]["agent_service"]["status"] == "healthy"


def test_health_response_never_leaks_connection_details(client, db, monkeypatch) -> None:
    """A failed probe must not echo hosts, credentials, or exception text."""

    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)
    secret_url = "postgresql+psycopg://leakuser:leakpassword@leakhost:5432/leakdb"
    broken = create_engine(
        secret_url,
        connect_args={"connect_timeout": 1},
    )
    app.dependency_overrides[get_health_engine] = lambda: broken
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    body = response.text.lower()
    for forbidden in (
        "leakuser",
        "leakpassword",
        "leakhost",
        "leakdb",
        "postgresql+psycopg",
        "traceback",
        "password",
        "secret",
        "token",
        "authorization",
    ):
        assert forbidden not in body
    assert response.json()["services"]["postgresql"]["detail"] == "database_unavailable"


def test_health_route_answers_within_the_probe_bound_when_dependencies_hang(
    client, db, monkeypatch
) -> None:
    """A hung dependency must not hold the health route open."""

    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SHARED_SECRET)
    monkeypatch.setenv("HEALTH_CHECK_TIMEOUT_SECONDS", "0.2")

    class HangingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(1.0)
            return httpx.Response(200, json={"status": "healthy", "service": "agent"})

    class SlowEngine:
        def connect(self):
            time.sleep(1.0)
            raise RuntimeError("never reached within the bound")

    app.state.agent_service_client = AgentServiceClient(
        HangingTransport(),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr(SHARED_SECRET),
    )
    app.dependency_overrides[get_health_engine] = lambda: SlowEngine()
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    # The reported probe duration is bounded by HEALTH_CHECK_TIMEOUT_SECONDS,
    # not by how long the hung dependency would have taken.
    assert body["duration_ms"] < 1000
    assert body["status"] == "unhealthy"
    assert body["services"]["postgresql"]["detail"] == "database_timeout"
    assert body["services"]["agent_service"]["detail"] == "agent_timeout"


def test_overall_status_is_degraded_when_agent_is_up_but_backend_has_no_credential(
    client, db, agent_client, monkeypatch
) -> None:
    """Agent answers, but protected calls would fail: degraded, not healthy."""

    monkeypatch.delenv("AGENT_SERVICE_SHARED_SECRET", raising=False)
    user = make_technical(db)

    response = client.get(
        "/api/v1/technical/health", headers=auth_header(db, user)
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "degraded"
    assert body["services"]["agent_service"]["status"] == "healthy"
    assert body["services"]["agent_connection"]["status"] == "degraded"
    assert body["services"]["agent_connection"]["detail"] == "agent_auth_not_configured"
    assert body["services"]["postgresql"]["status"] == "healthy"


def test_hr_session_cannot_read_technical_health(client, db) -> None:
    """Only the TechnicalSupport role may reach these routes."""

    hr = User(
        username="hr.user",
        password_hash=hash_password(PASSWORD),
        first_name="Hr",
        last_name="User",
        position="Recruiter",
        role="HR",
        display_name="Hr User",
    )
    db.add(hr)
    db.commit()
    issued = issue_session(db, hr.id)
    db.commit()

    response = client.get(
        "/api/v1/technical/health",
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )

    assert response.status_code == 401
