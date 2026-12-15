"""Authenticated assistant chat API tests using a mocked Agent Service."""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
from pydantic import SecretStr
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.dependencies.agent_client import get_agent_service_client
from app.api.v1.assistant_chat import router
from app.core.password import hash_password
from app.database.connection import get_db
from app.integrations.agents.agent_client import (
    AgentServiceClient,
    AgentServiceUnavailableError,
)
from app.models.user import User
from app.services.user_session import issue_session


SECRET = "assistant-test-secret"
ALLOWED = ("HR", "HRAdmin", "HRManagement")


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def enable_fk(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    with engine.begin() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL, "
            "position VARCHAR(150) NOT NULL, display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "role VARCHAR(32), is_system_account BOOLEAN NOT NULL DEFAULT 0)"
        )
        conn.exec_driver_sql(
            "CREATE TABLE user_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_client(db, *, handler=None):
    handler = handler or (lambda _request: httpx.Response(200, json={"answer": "Hello back"}))
    agent = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service.test",
        shared_secret=SecretStr(SECRET),
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service_client] = lambda: agent
    return TestClient(app), agent


def auth_header(db, role):
    user = User(
        username=f"{role}.user", password_hash=hash_password("very-strong-password"),
        first_name="Test", last_name="User", position="Staff", role=role,
    )
    db.add(user)
    db.flush()
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def test_valid_request_returns_agent_answer_and_exact_wire_contract(db):
    captured = {}
    def handler(request):
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        captured["authorization"] = request.headers.get("authorization")
        captured["correlation_id"] = request.headers.get("x-correlation-id")
        return httpx.Response(200, json={"answer": "Hello back"})
    client, agent = make_client(db, handler=handler)
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, "HR"), json={"message": "Hello"})
        assert response.status_code == 200
        assert response.json() == {"answer": "Hello back"}
        assert captured["path"] == "/api/v1/workflows/assistant-chat"
        assert captured["body"] == {"message": "Hello"}
        assert captured["authorization"] == f"AgentService {SECRET}"
        assert captured["correlation_id"]
    finally:
        asyncio.run(agent.aclose())


@pytest.mark.parametrize("role", ALLOWED)
def test_each_approved_role_can_chat(db, role):
    client, agent = make_client(db)
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, role), json={"message": "Hi"})
        assert response.status_code == 200
    finally:
        asyncio.run(agent.aclose())


def test_missing_or_invalid_session_is_401(db):
    client, agent = make_client(db)
    try:
        assert client.post("/api/v1/assistant/chat", json={"message": "Hi"}).status_code == 401
        assert client.post("/api/v1/assistant/chat", headers={"Authorization": "Bearer bad-token"}, json={"message": "Hi"}).status_code == 401
    finally:
        asyncio.run(agent.aclose())


@pytest.mark.parametrize("role", ["TechnicalSupport", "candidate"])
def test_non_hr_role_cannot_chat(db, role):
    client, agent = make_client(db)
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, role), json={"message": "Hi"})
        assert response.status_code == 401
    finally:
        asyncio.run(agent.aclose())


@pytest.mark.parametrize("payload", [{"message": ""}, {"message": "  "}, {"message": "x" * 8001}, {"message": "hi", "history": []}, {}])
def test_invalid_input_is_422(db, payload):
    client, agent = make_client(db)
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, "HR"), json=payload)
        assert response.status_code == 422
    finally:
        asyncio.run(agent.aclose())


def test_invalid_agent_response_is_502_and_safe(db):
    client, agent = make_client(db, handler=lambda _request: httpx.Response(200, json={"answer": "  "}))
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, "HR"), json={"message": "Hi"})
        assert response.status_code == 502
        assert "Traceback" not in response.text
    finally:
        asyncio.run(agent.aclose())


def test_oversized_agent_answer_is_502_and_safe(db):
    client, agent = make_client(
        db,
        handler=lambda _request: httpx.Response(
            200, json={"answer": "a" * 16001}
        ),
    )
    try:
        response = client.post(
            "/api/v1/assistant/chat",
            headers=auth_header(db, "HR"),
            json={"message": "Hi"},
        )
        assert response.status_code == 502
        assert response.json() == {
            "detail": "Agent Service returned an invalid response."
        }
        assert "a" * 100 not in response.text
    finally:
        asyncio.run(agent.aclose())


@pytest.mark.parametrize("exc,status", [(httpx.ReadTimeout("sensitive"), 504), (httpx.ConnectError("sensitive"), 502)])
def test_timeout_and_connection_error_map_safely(db, exc, status):
    def handler(_request):
        raise exc
    client, agent = make_client(db, handler=handler)
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, "HR"), json={"message": "Hi"})
        assert response.status_code == status
        assert "sensitive" not in response.text
        assert "Traceback" not in response.text
    finally:
        asyncio.run(agent.aclose())


def test_agent_http_504_maps_to_backend_504(db):
    client, agent = make_client(
        db,
        handler=lambda _request: httpx.Response(
            504, json={"detail": "sensitive upstream timeout"}
        ),
    )
    try:
        response = client.post(
            "/api/v1/assistant/chat",
            headers=auth_header(db, "HR"),
            json={"message": "Hi"},
        )
        assert response.status_code == 504
        assert response.json() == {"detail": "Agent Service request timed out."}
        assert "sensitive upstream timeout" not in response.text
    finally:
        asyncio.run(agent.aclose())


def test_agent_processing_http_error_maps_to_502(db):
    client, agent = make_client(db, handler=lambda _request: httpx.Response(503, json={"detail": "sensitive"}))
    try:
        response = client.post("/api/v1/assistant/chat", headers=auth_header(db, "HR"), json={"message": "Hi"})
        assert response.status_code == 502
        assert "sensitive" not in response.text
    finally:
        asyncio.run(agent.aclose())


def test_chat_failure_records_one_operational_event(monkeypatch):
    from app.integrations.agents import agent_client as agent_client_module

    recorded = []
    monkeypatch.setattr(
        agent_client_module,
        "_record_agent_service_failure",
        lambda category, *, http_status=None: recorded.append((category, http_status)),
    )

    def fail(_request):
        raise httpx.ConnectError("refused")

    agent = AgentServiceClient(
        httpx.MockTransport(fail),
        base_url="http://agent-service.test",
        shared_secret=SecretStr(SECRET),
    )

    async def call_chat():
        try:
            await agent.chat("Hi")
        finally:
            await agent.aclose()

    with pytest.raises(AgentServiceUnavailableError):
        asyncio.run(call_chat())

    assert recorded == [("agent_service_unavailable", None)]
