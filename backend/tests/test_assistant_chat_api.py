"""Authenticated exam-scoped AI-FR-04 API tests with a mocked Agent Service."""

import asyncio
import json
import os
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.agent_client import get_agent_service_client  # noqa: E402
from app.api.v1.assistant_chat import router  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.integrations.agents.agent_client import (  # noqa: E402
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.integrations.agents.hr_reporting_contracts import (  # noqa: E402
    NaturalLanguageReportingOutput,
)
from app.models.assessment_attempt import AttemptStatus  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import hr_reporting_orchestrator as orchestrator  # noqa: E402
from app.services.attempt_status_counts import AttemptStatusCount, AttemptStatusCounts  # noqa: E402
from app.services.exam_score_statistics import ExamScoreStatistics  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402


EXAM_DDL = (
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL, "
    "duration_minutes INTEGER NOT NULL, available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, created_by_hr_user_id INTEGER NOT NULL)"
)
EXAM_ROWS = (
    "(10, 'Selected', NULL, 'Published', 25, '2026-01-01', '2027-01-01', 900),"
    "(20, 'Other', NULL, 'Published', 25, '2026-01-01', '2027-01-01', 900)"
)


class MockReportingAgent:
    def __init__(self, *, error=None):
        self.error = error
        self.reporting_calls = []
        self.chat_calls = 0

    async def hr_reporting(self, payload):
        self.reporting_calls.append(payload)
        if self.error is not None:
            raise self.error
        return NaturalLanguageReportingOutput(
            category=payload.root.category,
            result_state=payload.root.result.state,
            explanation="گزارش آزمون آماده است.",
        )

    async def chat(self, _message):
        self.chat_calls += 1
        raise AssertionError("AI-FR-04 must not call AgentServiceClient.chat")


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) "
            "NOT NULL, first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) "
            "NOT NULL, position VARCHAR(150) NOT NULL, display_name VARCHAR(255), "
            "profile_image_reference VARCHAR(500), role VARCHAR(32), "
            "is_system_account BOOLEAN NOT NULL DEFAULT 0)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
        connection.exec_driver_sql(EXAM_DDL)
        connection.exec_driver_sql(f"INSERT INTO exams VALUES {EXAM_ROWS}")
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_client(db, *, agent=None):
    agent = agent or MockReportingAgent()
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service_client] = lambda: agent
    return TestClient(app), agent


def auth_header(db, role):
    user = User(
        username=f"{role}.user",
        password_hash=hash_password("very-strong-password"),
        first_name="Test",
        last_name="User",
        position="Staff",
        role=role,
    )
    db.add(user)
    db.flush()
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def enable_status_report(monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(
                    status,
                    1 if exam_id == 20 and status is AttemptStatus.SUBMITTED else 0,
                )
                for status in AttemptStatus
            ),
        ),
    )


def test_valid_request_sends_scoped_structured_input_and_maps_explanation(
    db, monkeypatch
):
    enable_status_report(monkeypatch)
    client, agent = make_client(db)
    raw_question = "تعداد تلاش‌ها به تفکیک وضعیت چقدر است؟"

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": raw_question, "exam_id": 20},
    )

    assert response.status_code == 200
    assert response.json() == {"answer": "گزارش آزمون آماده است.", "report_attempt_ids": []}
    assert len(agent.reporting_calls) == 1
    assert agent.chat_calls == 0
    payload = agent.reporting_calls[0].model_dump(mode="json")
    assert payload["category"] == "attempt_counts_by_status"
    assert payload["result"]["data"]["status_counts"][-1] == {
        "status": "Cancelled",
        "count": 0,
    }
    serialized = str(payload)
    for private_value in (
        raw_question,
        "CandidatePrivate",
        "private@example.test",
        "+491234567",
        "991",
        "881",
        "exam_id",
    ):
        assert private_value not in serialized


@pytest.mark.parametrize("role", ["HR", "HRAdmin", "HRManagement"])
@pytest.mark.parametrize("exam_id", [10, 20])
def test_all_hr_roles_can_report_for_any_existing_exam(
    db, monkeypatch, role, exam_id
):
    enable_status_report(monkeypatch)
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, role),
        json={"message": "تعداد تلاش‌ها به تفکیک وضعیت", "exam_id": exam_id},
    )

    assert response.status_code == 200
    assert len(agent.reporting_calls) == 1


@pytest.mark.parametrize("role", ["TechnicalSupport", "candidate"])
def test_non_hr_roles_cannot_access_reporting(db, role):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, role),
        json={"message": "سلام", "exam_id": 10},
    )

    assert response.status_code == 401
    assert agent.reporting_calls == []


def test_missing_or_invalid_session_is_401(db):
    client, _agent = make_client(db)
    assert client.post(
        "/api/v1/assistant/chat",
        json={"message": "سلام", "exam_id": 10},
    ).status_code == 401
    assert client.post(
        "/api/v1/assistant/chat",
        headers={"Authorization": "Bearer invalid"},
        json={"message": "سلام", "exam_id": 10},
    ).status_code == 401


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "سلام"},
        {"message": "سلام", "exam_id": 0},
        {"message": "سلام", "exam_id": -1},
        {"message": "سلام", "exam_id": True},
        {"message": "سلام", "exam_id": "10"},
        {"message": "سلام", "exam_id": 10.5},
        {"message": "سلام", "exam_id": None},
        {"message": "", "exam_id": 10},
        {"message": "  ", "exam_id": 10},
        {"message": "x" * 8001, "exam_id": 10},
        {"message": "سلام", "exam_id": 10, "history": []},
    ],
)
def test_invalid_request_is_rejected_without_agent_call(db, payload):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json=payload,
    )

    assert response.status_code == 422
    assert agent.reporting_calls == []


def test_unknown_exam_is_rejected_without_agent_call(db):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "سلام", "exam_id": 404},
    )

    assert response.status_code == 404
    assert agent.reporting_calls == []


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("سلام", "خارج از گزارش‌های پشتیبانی‌شده"),
        (
            "میانگین نمره آزمون و ضبط ناقص",
            orchestrator.UNSUPPORTED_QUERY_MESSAGE,
        ),
    ],
)
def test_unsupported_and_ambiguous_never_call_agent(db, message, expected):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": message, "exam_id": 10},
    )

    assert response.status_code == 200
    assert response.json() == {"answer": expected, "report_attempt_ids": []}
    assert agent.reporting_calls == []
    assert agent.chat_calls == 0


def test_highest_event_ties_are_returned_separately_from_agent_payload(db, monkeypatch):
    from app.services.highest_event_count_report import HighestEventCountReport

    monkeypatch.setattr(
        orchestrator,
        "load_highest_event_count_report",
        lambda _db, *, exam_id: HighestEventCountReport(
            state="available",
            maximum_recorded_event_count=4,
            tied_attempt_count=2,
            tied_attempt_ids=(991, 992),
        ),
    )
    client, agent = make_client(db)
    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "کدام تلاش‌ها بیشترین تعداد رخداد ثبت‌شده را دارند؟", "exam_id": 20},
    )

    assert response.status_code == 200
    assert response.json() == {
        "answer": "گزارش آزمون آماده است.",
        "report_attempt_ids": [991, 992],
    }
    sent = str(agent.reporting_calls[0].model_dump(mode="json"))
    assert "991" not in sent and "992" not in sent
    assert "candidate_id" not in sent and "exam_id" not in sent


def test_recording_report_stays_blocked_pending_issue_48_decision(db):
    client, agent = make_client(db)
    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "کدام تلاش‌ها دارای ضبط ناقص هستند؟", "exam_id": 10},
    )

    assert response.status_code == 200
    assert response.json()["answer"] == orchestrator.RECORDING_REPORT_BLOCKED_MESSAGE
    assert agent.reporting_calls == []
    assert agent.chat_calls == 0


def test_empty_supported_report_keeps_empty_state_for_agent_workflow(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_exam_score_statistics",
        lambda _db, _exam_id: ExamScoreStatistics(
            state="empty",
            eligible_finalized_score_count=0,
        ),
    )
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "میانگین نمره آزمون", "exam_id": 10},
    )

    assert response.status_code == 200
    assert agent.chat_calls == 0
    assert len(agent.reporting_calls) == 1
    assert agent.reporting_calls[0].root.result.state == "empty"


def test_full_api_to_agent_client_path_uses_only_hr_reporting(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_exam_score_statistics",
        lambda _db, _exam_id: ExamScoreStatistics(
            state="empty",
            eligible_finalized_score_count=0,
        ),
    )
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["authorization"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "category": "exam_score_statistics",
                "result_state": "empty",
                "explanation": "برای این گزارش نتیجه‌ای در دسترس نیست.",
            },
        )

    agent = AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service.test",
        shared_secret=SecretStr("assistant-test-secret"),
    )
    client, _agent = make_client(db, agent=agent)
    raw_question = "میانگین نمره آزمون من چقدر است؟"

    try:
        response = client.post(
            "/api/v1/assistant/chat",
            headers=auth_header(db, "HR"),
            json={"message": raw_question, "exam_id": 20},
        )
    finally:
        asyncio.run(agent.aclose())

    assert response.status_code == 200
    assert response.json() == {
        "answer": "برای این گزارش نتیجه‌ای در دسترس نیست.",
        "report_attempt_ids": [],
    }
    assert captured["url"] == "http://agent-service.test/api/v1/workflows/hr-reporting"
    assert captured["authorization"] == "AgentService assistant-test-secret"
    assert set(captured["body"]) == {"category", "result"}
    assert captured["body"]["category"] == "exam_score_statistics"
    assert captured["body"]["result"] == {
        "state": "empty",
        "eligible_finalized_score_count": 0,
    }
    assert raw_question not in json.dumps(captured["body"], ensure_ascii=False)
    assert "exam_id" not in captured["body"]


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_detail"),
    [
        (
            AgentServiceTimeoutError(),
            504,
            "Agent Service request timed out.",
        ),
        (
            AgentServiceResponseError(),
            502,
            "Agent Service returned an invalid response.",
        ),
        (
            AgentServiceUnavailableError(),
            502,
            "Agent Service could not complete the request.",
        ),
        (
            AgentServiceAuthenticationNotConfiguredError(),
            502,
            "Agent Service could not complete the request.",
        ),
        (
            AgentServiceHTTPError(503),
            502,
            "Agent Service could not complete the request.",
        ),
        (
            AgentServiceHTTPError(504),
            504,
            "Agent Service request timed out.",
        ),
    ],
)
def test_agent_failures_map_to_safe_responses(
    db, monkeypatch, error, expected_status, expected_detail
):
    enable_status_report(monkeypatch)
    client, agent = make_client(db, agent=MockReportingAgent(error=error))

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "تعداد تلاش‌ها به تفکیک وضعیت", "exam_id": 10},
    )

    assert response.status_code == expected_status
    assert response.json() == {"detail": expected_detail}
    assert "Traceback" not in response.text
    assert agent.chat_calls == 0
