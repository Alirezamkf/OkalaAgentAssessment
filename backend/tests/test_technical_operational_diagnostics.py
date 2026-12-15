"""Focused tests for Technical Support operational diagnostics.

Covers the operational event store, the events recorded by the real failure
paths, the diagnostics API filters and pagination, authorization, and the
redaction guarantees.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.v1.technical import get_health_engine
from app.core.password import hash_password
from app.core.correlation import (
    bind_correlation_id,
    correlation_id_fingerprint,
)
from app.database.connection import get_db
from app.integrations.agents.agent_client import AgentServiceClient
from app.main import app
from app.models.user import User
from app.services.operational_events import (
    OperationalEvent,
    OperationalEventBuffer,
    OperationalEventQuery,
    clear_operational_events,
    operational_event_buffer,
    query_operational_events,
    record_operational_event,
    sanitize_operational_text,
)
from app.services.technical_health import reset_availability_transitions
from app.services.user_session import issue_session

PASSWORD = "a-very-strong-password"
DIAGNOSTICS_PATH = "/api/v1/technical/diagnostics"


@pytest.fixture(autouse=True)
def clean_event_state():
    clear_operational_events()
    reset_availability_transitions()
    yield
    clear_operational_events()
    reset_availability_transitions()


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
def healthy_health_engine():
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
def healthy_agent_client():
    """A real AgentServiceClient whose transport answers ``GET /health``."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": "healthy", "service": "agent"})

    return AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001",
        shared_secret=SecretStr("s" * 32),
    )


@pytest.fixture
def client(db, healthy_health_engine, healthy_agent_client, monkeypatch):
    """The real application with healthy probes, so only test events appear."""

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_health_engine] = lambda: healthy_health_engine
    app.state.agent_service_client = healthy_agent_client
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", "s" * 32)
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.state.agent_service_client = None


def make_user(db: Session, username: str, role: str) -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Staff",
        role=role,
        display_name="Test User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: User) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def technical_headers(db: Session) -> dict[str, str]:
    return auth_header(db, make_user(db, "tech.user", "TechnicalSupport"))


# ---------------------------------------------------------------------------
# 1. Event creation, severity, and category
# ---------------------------------------------------------------------------


def test_recording_an_event_stores_its_metadata() -> None:
    event = record_operational_event(
        category="database_error",
        severity="error",
        service="postgresql",
        message="PostgreSQL connectivity failure",
        http_status=503,
        error_type="OperationalError",
    )

    assert event.event_id
    assert event.severity == "error"
    assert event.category == "database_error"
    assert event.service == "postgresql"
    assert event.message == "PostgreSQL connectivity failure"
    assert event.http_status == 503
    assert event.error_type == "OperationalError"
    assert event.timestamp.tzinfo is not None

    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].event_id == event.event_id


def test_event_is_also_written_to_the_standard_log(caplog) -> None:
    with caplog.at_level(logging.INFO):
        record_operational_event(
            category="application_error",
            severity="error",
            service="backend",
            message="Unhandled application error on GET /api/v1/exams",
            http_status=500,
            error_type="RuntimeError",
        )

    assert any(
        record.getMessage() == "Unhandled application error on GET /api/v1/exams"
        and getattr(record, "operational_category", None) == "application_error"
        for record in caplog.records
    )


# ---------------------------------------------------------------------------
# 2. Correlation ID preservation
# ---------------------------------------------------------------------------


def test_event_carries_the_correlation_fingerprint_not_the_raw_id() -> None:
    raw_id = "correlation-abc-123"

    with bind_correlation_id(raw_id):
        event = record_operational_event(
            category="agent_service_error",
            severity="error",
            service="agent_service",
            message="Agent Service call failed: agent_service_timeout",
        )

    assert event.correlation_fingerprint == correlation_id_fingerprint(raw_id)
    assert raw_id not in (event.message or "")


def test_diagnostics_can_look_up_by_raw_correlation_id(client, db) -> None:
    raw_id = "lookup-correlation-1"
    with bind_correlation_id(raw_id):
        record_operational_event(
            category="agent_service_error",
            severity="error",
            service="agent_service",
            message="Agent Service call failed: agent_service_unavailable",
        )
    with bind_correlation_id("a-different-correlation"):
        record_operational_event(
            category="agent_service_error",
            severity="error",
            service="agent_service",
            message="Agent Service call failed: agent_service_timeout",
        )

    response = client.get(
        DIAGNOSTICS_PATH,
        params={"correlation_id": raw_id},
        headers=technical_headers(db),
    )

    assert response.status_code == 200
    events = response.json()["events"]["events"]
    assert len(events) == 1
    assert events[0]["message"] == "Agent Service call failed: agent_service_unavailable"
    assert raw_id not in response.text


# ---------------------------------------------------------------------------
# 3. Real failure paths record events
# ---------------------------------------------------------------------------


def test_technical_route_refusal_records_an_authentication_event(client, db) -> None:
    response = client.get(DIAGNOSTICS_PATH)

    assert response.status_code == 401
    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].category == "authentication_failure"
    assert stored[0].service == "backend"
    assert stored[0].http_status == 401
    assert stored[0].error_type == "missing_credentials"


def test_hr_session_on_technical_route_records_an_authorization_event(client, db) -> None:
    hr_user = make_user(db, "hr.user", "HR")

    response = client.get(DIAGNOSTICS_PATH, headers=auth_header(db, hr_user))

    assert response.status_code == 401
    stored, _ = query_operational_events(
        OperationalEventQuery(category="authorization_failure")
    )
    assert len(stored) == 1
    assert stored[0].error_type == "role_not_permitted"


def test_staff_login_failure_records_an_event_without_the_username(client, db) -> None:
    response = client.post(
        "/api/v1/auth/staff-login",
        json={"username": "nobody.here", "password": "wrong-password-value"},
    )

    assert response.status_code == 401
    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].category == "authentication_failure"
    assert stored[0].error_type == "invalid_credentials"
    assert "nobody.here" not in stored[0].message
    assert "wrong-password-value" not in stored[0].message


def test_agent_service_failure_records_an_event(monkeypatch) -> None:
    import asyncio

    from app.integrations.agents import agent_client as agent_module

    async def fail(*args, **kwargs):
        raise agent_module.AgentServiceTimeoutError()

    client = agent_module.AgentServiceClient(
        base_url="http://agent.invalid",
        shared_secret=None,
    )
    monkeypatch.setattr(client, "post_workflow", fail)

    with pytest.raises(agent_module.AgentServiceTimeoutError):
        asyncio.run(
            client.summarize_attempt_events(
                agent_module.AttemptEventSummaryRequest(events=[])
            )
        )

    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].category == "agent_service_error"
    assert stored[0].service == "agent_service"
    assert stored[0].severity == "error"
    assert stored[0].error_type == "agent_service_timeout"


def test_unhandled_exception_records_an_event_and_returns_bare_500() -> None:
    from fastapi import FastAPI

    from app.core.exceptions import unhandled_exception_handler

    isolated = FastAPI()
    isolated.add_exception_handler(Exception, unhandled_exception_handler)

    @isolated.get("/explode")
    def explode():
        raise RuntimeError("secret-value-in-exception-text")

    with TestClient(isolated, raise_server_exceptions=False) as lenient:
        response = lenient.get("/explode")

    assert response.status_code == 500
    assert "secret-value-in-exception-text" not in response.text

    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].category == "application_error"
    assert stored[0].error_type == "RuntimeError"
    assert stored[0].http_status == 500
    assert "secret-value-in-exception-text" not in stored[0].message


# ---------------------------------------------------------------------------
# 4. Pagination and filtering
# ---------------------------------------------------------------------------


def _seed_events() -> None:
    now = datetime.now(timezone.utc)
    for index in range(5):
        record_operational_event(
            category="agent_service_error" if index % 2 else "database_error",
            severity="error" if index % 2 else "warning",
            service="agent_service" if index % 2 else "postgresql",
            message=f"event-{index}",
            http_status=500 + index,
        )
    # An event with an explicit older timestamp, for the time-range filter.
    buffer = operational_event_buffer()
    buffer.add(
        OperationalEvent(
            event_id="old-event",
            timestamp=now - timedelta(days=2),
            severity="info",
            service="backend",
            category="availability_transition",
            message="old-event",
        )
    )


def test_events_are_returned_newest_first() -> None:
    _seed_events()

    events, total = query_operational_events(OperationalEventQuery(limit=10))

    assert total == 6
    assert events[0].message == "event-4"
    assert events[-1].message == "old-event"


def test_pagination_slices_the_result_and_reports_the_total() -> None:
    _seed_events()

    first, total = query_operational_events(OperationalEventQuery(limit=2, offset=0))
    second, _ = query_operational_events(OperationalEventQuery(limit=2, offset=2))

    assert total == 6
    assert [event.message for event in first] == ["event-4", "event-3"]
    assert [event.message for event in second] == ["event-2", "event-1"]


def test_filters_narrow_by_severity_service_and_category() -> None:
    _seed_events()

    by_severity, _ = query_operational_events(
        OperationalEventQuery(severity="warning")
    )
    by_service, _ = query_operational_events(
        OperationalEventQuery(service="agent_service")
    )
    by_category, _ = query_operational_events(
        OperationalEventQuery(category="database_error")
    )

    assert {event.message for event in by_severity} == {"event-0", "event-2", "event-4"}
    assert {event.message for event in by_service} == {"event-1", "event-3"}
    assert {event.message for event in by_category} == {"event-0", "event-2", "event-4"}


def test_time_range_filter_excludes_older_events() -> None:
    _seed_events()
    since = datetime.now(timezone.utc) - timedelta(hours=1)

    events, total = query_operational_events(OperationalEventQuery(since=since))

    assert total == 5
    assert all(event.message != "old-event" for event in events)


def test_api_applies_filters_and_pagination(client, db) -> None:
    _seed_events()

    response = client.get(
        DIAGNOSTICS_PATH,
        params={"service": "agent_service", "limit": 1, "offset": 0},
        headers=technical_headers(db),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["events"]["total"] == 2
    assert body["events"]["limit"] == 1
    assert body["events"]["offset"] == 0
    assert len(body["events"]["events"]) == 1
    assert body["events"]["events"][0]["service"] == "agent_service"


def test_api_rejects_an_unknown_filter_value(client, db) -> None:
    response = client.get(
        DIAGNOSTICS_PATH,
        params={"severity": "catastrophic"},
        headers=technical_headers(db),
    )

    assert response.status_code == 422


def test_api_rejects_an_out_of_range_page_size(client, db) -> None:
    response = client.get(
        DIAGNOSTICS_PATH,
        params={"limit": 5000},
        headers=technical_headers(db),
    )

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# 4b. Availability transitions
# ---------------------------------------------------------------------------


def test_health_probe_records_a_transition_when_a_dependency_goes_down() -> None:
    import asyncio

    from app.schemas.technical import ServiceHealth, TechnicalServiceHealth
    from app.services.technical_health import record_health_transitions

    def services(postgres: str, agent: str) -> TechnicalServiceHealth:
        return TechnicalServiceHealth(
            backend=ServiceHealth(status="healthy"),
            postgresql=ServiceHealth(status=postgres),
            agent_service=ServiceHealth(status=agent),
            agent_connection=ServiceHealth(status=agent),
        )

    record_health_transitions(services("healthy", "healthy"))
    assert query_operational_events(OperationalEventQuery())[1] == 0

    record_health_transitions(services("unhealthy", "healthy"))
    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 1
    assert stored[0].service == "postgresql"
    assert stored[0].category == "database_error"
    assert stored[0].severity == "error"

    # Staying down adds nothing: polling cannot flood the buffer.
    record_health_transitions(services("unhealthy", "healthy"))
    assert query_operational_events(OperationalEventQuery())[1] == 1

    # Recovery is recorded once.
    record_health_transitions(services("healthy", "healthy"))
    stored, total = query_operational_events(OperationalEventQuery())
    assert total == 2
    assert stored[0].severity == "info"
    assert "recovered" in stored[0].message


def test_health_route_does_not_record_an_event_when_all_is_healthy(client, db) -> None:
    response = client.get(
        "/api/v1/technical/health", headers=technical_headers(db)
    )

    assert response.status_code == 200
    assert query_operational_events(OperationalEventQuery())[1] == 0


# ---------------------------------------------------------------------------
# 5. Authorization
# ---------------------------------------------------------------------------


def test_technical_user_can_read_diagnostics(client, db) -> None:
    response = client.get(DIAGNOSTICS_PATH, headers=technical_headers(db))

    assert response.status_code == 200
    body = response.json()
    assert body["diagnostics_scope"] == "operational"
    assert body["events"]["events"] == []


def test_hr_user_cannot_read_diagnostics(client, db) -> None:
    hr_user = make_user(db, "hr.user", "HR")

    response = client.get(DIAGNOSTICS_PATH, headers=auth_header(db, hr_user))

    assert response.status_code == 401


def test_unauthenticated_caller_cannot_read_diagnostics(client, db) -> None:
    assert client.get(DIAGNOSTICS_PATH).status_code == 401


# ---------------------------------------------------------------------------
# 6. Redaction and no exam or HR information
# ---------------------------------------------------------------------------


def test_sanitize_removes_authorization_and_credential_pairs() -> None:
    sanitized = sanitize_operational_text(
        "Authorization: Bearer abc.def.ghi password=hunter2 "
        "token: tok_1234567890abcdefghijklmnopqrstuvwxyz"
    )

    assert "abc.def.ghi" not in sanitized
    assert "hunter2" not in sanitized
    assert "tok_1234567890abcdefghijklmnopqrstuvwxyz" not in sanitized
    assert "[redacted]" in sanitized


def test_sanitize_removes_a_configured_shared_secret(monkeypatch) -> None:
    secret = "s" * 40
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", secret)

    sanitized = sanitize_operational_text(f"upstream rejected {secret}")

    assert secret not in sanitized
    assert "[redacted]" in sanitized


def test_sanitize_bounds_the_message_length() -> None:
    sanitized = sanitize_operational_text("x" * 5000)

    assert len(sanitized) <= 200


def test_a_very_short_configured_secret_does_not_mangle_ordinary_words(
    monkeypatch,
) -> None:
    # A one-character database password would otherwise redact that letter
    # everywhere, turning "OperationalError" into "O[redacted]erationalError".
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://u:p@localhost:5432/db")

    assert sanitize_operational_text("OperationalError") == "OperationalError"


def test_recorded_event_never_contains_a_submitted_credential(client, db) -> None:
    header_value = "Bearer super-secret-session-token-value"

    client.get(DIAGNOSTICS_PATH, headers={"Authorization": header_value})

    stored, _ = query_operational_events(OperationalEventQuery())
    assert stored
    assert all("super-secret-session-token-value" not in event.message for event in stored)


def test_diagnostics_response_exposes_no_exam_or_hr_fields(client, db) -> None:
    _seed_events()

    response = client.get(DIAGNOSTICS_PATH, headers=technical_headers(db))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "service",
        "status",
        "diagnostics_scope",
        "checked_at",
        "duration_ms",
        "services",
        "events",
    }
    forbidden = (
        "question",
        "answer_key",
        "candidate",
        "recording",
        "hr_report",
        "decision",
        "stack",
        "traceback",
        "database_url",
        "password",
    )
    lowered = response.text.lower()
    for fragment in forbidden:
        assert fragment not in lowered


def test_buffer_is_bounded() -> None:
    buffer = OperationalEventBuffer(max_size=3)
    for index in range(10):
        buffer.add(
            OperationalEvent(
                event_id=f"id-{index}",
                timestamp=datetime.now(timezone.utc),
                severity="info",
                service="backend",
                category="availability_transition",
                message=f"event-{index}",
            )
        )

    snapshot = buffer.snapshot()
    assert len(snapshot) == 3
    assert [event.message for event in snapshot] == ["event-7", "event-8", "event-9"]


def test_buffer_rejects_a_non_positive_size() -> None:
    with pytest.raises(ValueError):
        OperationalEventBuffer(max_size=0)
