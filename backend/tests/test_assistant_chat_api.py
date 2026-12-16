"""Authenticated AI-FR-04 API tests with a mocked Agent Service."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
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
        connection.exec_driver_sql(
            "CREATE TABLE exam_templates (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
            "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
            "created_at DATETIME, updated_at DATETIME)"
        )
        connection.exec_driver_sql(
            "INSERT INTO exam_templates VALUES "
            "(10, 'Selected', NULL, 900, '2026-01-01', '2026-01-01'), "
            "(20, 'Other', NULL, 900, '2026-01-01', '2026-01-01')"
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
        lambda _db: AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(
                    status,
                    1 if status is AttemptStatus.SUBMITTED else 0,
                )
                for status in AttemptStatus
            ),
        ),
    )


def test_valid_request_sends_global_structured_input_and_maps_explanation(
    db, monkeypatch
):
    enable_status_report(monkeypatch)
    client, agent = make_client(db)
    raw_question = "تعداد تلاش‌ها به تفکیک وضعیت چقدر است؟"

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": raw_question},
    )

    assert response.status_code == 200
    assert response.json() == {
        "answer": "گزارش آزمون آماده است.",
        "report_attempt_ids": [],
        "requires_exam_template_selection": False,
        "agent_unavailable": False,
    }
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
def test_all_hr_roles_can_run_global_reports(db, monkeypatch, role):
    enable_status_report(monkeypatch)
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, role),
        json={"message": "تعداد تلاش‌ها به تفکیک وضعیت"},
    )

    assert response.status_code == 200
    assert len(agent.reporting_calls) == 1


@pytest.mark.parametrize("role", ["TechnicalSupport", "candidate"])
def test_non_hr_roles_cannot_access_reporting(db, role):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, role),
        json={"message": "سلام"},
    )

    assert response.status_code == 401
    assert agent.reporting_calls == []


def test_missing_or_invalid_session_is_401(db):
    client, _agent = make_client(db)
    assert client.post(
        "/api/v1/assistant/chat",
        json={"message": "سلام"},
    ).status_code == 401
    assert client.post(
        "/api/v1/assistant/chat",
        headers={"Authorization": "Bearer invalid"},
        json={"message": "سلام"},
    ).status_code == 401


@pytest.mark.parametrize(
    "payload",
    [
        {"message": "سلام", "exam_template_id": 0},
        {"message": "سلام", "exam_template_id": -1},
        {"message": "سلام", "exam_template_id": True},
        {"message": "سلام", "exam_template_id": "10"},
        {"message": "سلام", "exam_template_id": 10.5},
        {"message": "سلام", "exam_template_id": 10, "history": []},
        {"message": "تعداد تلاش‌ها به تفکیک وضعیت", "exam_id": 10},
        {"message": ""},
        {"message": "  "},
        {"message": "x" * 8001},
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


def test_unknown_template_is_rejected_without_agent_call(db):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "میانگین نمره آزمون", "exam_template_id": 404},
    )

    assert response.status_code == 404
    assert agent.reporting_calls == []


def test_score_report_requests_template_before_calling_agent(db):
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "میانگین نمره آزمون"},
    )

    assert response.status_code == 200
    assert response.json()["requires_exam_template_selection"] is True
    assert response.json()["agent_unavailable"] is False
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
        json={"message": message},
    )

    assert response.status_code == 200
    assert response.json() == {
        "answer": expected,
        "report_attempt_ids": [],
        "requires_exam_template_selection": False,
        "agent_unavailable": False,
    }
    assert agent.reporting_calls == []
    assert agent.chat_calls == 0


def test_highest_event_ties_are_returned_separately_from_agent_payload(db, monkeypatch):
    from app.services.highest_event_count_report import HighestEventCountReport

    monkeypatch.setattr(
        orchestrator,
        "load_highest_event_count_report",
        lambda _db: HighestEventCountReport(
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
        json={"message": "کدام تلاش‌ها بیشترین تعداد رخداد ثبت‌شده را دارند؟"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "answer": "گزارش آزمون آماده است.",
        "report_attempt_ids": [991, 992],
        "requires_exam_template_selection": False,
        "agent_unavailable": False,
    }
    sent = str(agent.reporting_calls[0].model_dump(mode="json"))
    assert "991" not in sent and "992" not in sent
    assert "candidate_id" not in sent and "exam_id" not in sent


def test_recording_report_stays_blocked_pending_issue_48_decision(db):
    client, agent = make_client(db)
    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "کدام تلاش‌ها دارای ضبط ناقص هستند؟"},
    )

    assert response.status_code == 200
    assert response.json()["answer"] == orchestrator.RECORDING_REPORT_BLOCKED_MESSAGE
    assert agent.reporting_calls == []
    assert agent.chat_calls == 0


def test_empty_supported_report_keeps_empty_state_for_agent_workflow(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_exam_template_score_statistics",
        lambda _db, _exam_id: ExamScoreStatistics(
            state="empty",
            eligible_finalized_score_count=0,
        ),
    )
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "میانگین نمره آزمون", "exam_template_id": 10},
    )

    assert response.status_code == 200
    assert agent.chat_calls == 0
    assert len(agent.reporting_calls) == 1
    assert agent.reporting_calls[0].root.result.state == "empty"


def test_full_api_to_agent_client_path_uses_only_hr_reporting(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_exam_template_score_statistics",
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
            json={"message": raw_question, "exam_template_id": 20},
        )
    finally:
        asyncio.run(agent.aclose())

    assert response.status_code == 200
    assert response.json() == {
        "answer": "برای این گزارش نتیجه‌ای در دسترس نیست.",
        "report_attempt_ids": [],
        "requires_exam_template_selection": False,
        "agent_unavailable": False,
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
    "error",
    [
        AgentServiceTimeoutError(),
        AgentServiceResponseError(),
        AgentServiceUnavailableError(),
        AgentServiceAuthenticationNotConfiguredError(),
        AgentServiceHTTPError(503),
        AgentServiceHTTPError(504),
    ],
)
def test_agent_failures_keep_calculated_backend_result(db, monkeypatch, error):
    enable_status_report(monkeypatch)
    client, agent = make_client(db, agent=MockReportingAgent(error=error))

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "تعداد تلاش‌ها به تفکیک وضعیت"},
    )

    assert response.status_code == 200
    assert response.json()["agent_unavailable"] is True
    assert "Submitted" in response.json()["answer"]
    assert response.json()["requires_exam_template_selection"] is False
    assert agent.chat_calls == 0


def test_calculation_failure_is_separate_from_agent_failure(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        Mock(side_effect=SQLAlchemyError("database failure")),
    )
    client, agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/chat",
        headers=auth_header(db, "HR"),
        json={"message": "تعداد تلاش‌ها به تفکیک وضعیت"},
    )

    assert response.status_code == 500
    assert response.json() == {"detail": "Report calculation failed"}
    assert agent.reporting_calls == []


class FakeTelegramRedis:
    def __init__(self, values):
        self.values = dict(values)
        self.closed = False

    def get(self, name):
        return self.values.get(name)

    def delete(self, *names):
        for name in names:
            self.values.pop(name, None)

    def close(self):
        self.closed = True


@pytest.mark.parametrize("role", ["HR", "HRAdmin", "HRManagement"])
def test_telegram_assistant_accepts_linked_hr_and_shared_secret(db, monkeypatch, role):
    import app.api.v1.assistant_chat as assistant_module
    from app.schemas.assistant_chat import AssistantChatResponse

    user = User(
        username=f"telegram.{role}",
        password_hash=hash_password("very-strong-password"),
        first_name="Telegram",
        last_name="HR",
        position="HR",
        role=role,
    )
    db.add(user)
    db.commit()
    telegram_id = 7654321
    redis = FakeTelegramRedis({f"okala:telegram:link:{telegram_id}": str(user.id)})
    monkeypatch.setenv("TELEGRAM_BOT_SHARED_SECRET", "test-telegram-secret")
    monkeypatch.setenv("REDIS_URL", "redis://test/0")
    monkeypatch.setattr(assistant_module, "create_redis_client", lambda _url: redis)

    async def fake_assistant_chat(request, identity, session, agent):
        assert request.message == "گزارش وضعیت آزمون‌ها"
        assert identity.user.id == user.id
        assert identity.role == role
        return AssistantChatResponse(answer="گزارش آماده است.")

    monkeypatch.setattr(assistant_module, "assistant_chat", fake_assistant_chat)
    client, _agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/telegram-chat",
        headers={"X-Telegram-Service-Secret": "test-telegram-secret"},
        json={"telegram_user_id": telegram_id, "message": "گزارش وضعیت آزمون‌ها"},
    )

    assert response.status_code == 200
    assert response.json()["answer"] == "گزارش آماده است."
    assert redis.closed is True


def test_telegram_assistant_rejects_invalid_secret_before_redis_lookup(db, monkeypatch):
    import app.api.v1.assistant_chat as assistant_module

    monkeypatch.setenv("TELEGRAM_BOT_SHARED_SECRET", "expected-secret")
    monkeypatch.setattr(
        assistant_module,
        "create_redis_client",
        lambda _url: pytest.fail("Redis must not be accessed for an invalid service secret"),
    )
    monkeypatch.setenv("REDIS_URL", "redis://test/0")
    client, _agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/telegram-chat",
        headers={"X-Telegram-Service-Secret": "wrong-secret"},
        json={"telegram_user_id": 7654321, "message": "سلام"},
    )

    assert response.status_code == 401


def test_telegram_assistant_rejects_unlinked_user(db, monkeypatch):
    import app.api.v1.assistant_chat as assistant_module

    redis = FakeTelegramRedis({})
    monkeypatch.setenv("TELEGRAM_BOT_SHARED_SECRET", "test-telegram-secret")
    monkeypatch.setenv("REDIS_URL", "redis://test/0")
    monkeypatch.setattr(assistant_module, "create_redis_client", lambda _url: redis)
    client, _agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/telegram-chat",
        headers={"X-Telegram-Service-Secret": "test-telegram-secret"},
        json={"telegram_user_id": 7654321, "message": "سلام"},
    )

    assert response.status_code == 401
    assert redis.closed is True


def test_telegram_assistant_rejects_non_hr_role_and_removes_stale_link(db, monkeypatch):
    import app.api.v1.assistant_chat as assistant_module

    user = User(
        username="telegram.nonhr",
        password_hash=hash_password("very-strong-password"),
        first_name="Non",
        last_name="HR",
        position="Support",
        role="TechnicalSupport",
    )
    db.add(user)
    db.commit()
    telegram_id = 7654321
    link_key = f"okala:telegram:link:{telegram_id}"
    redis = FakeTelegramRedis({link_key: str(user.id), f"okala:telegram:user:{user.id}": str(telegram_id)})
    monkeypatch.setenv("TELEGRAM_BOT_SHARED_SECRET", "test-telegram-secret")
    monkeypatch.setenv("REDIS_URL", "redis://test/0")
    monkeypatch.setattr(assistant_module, "create_redis_client", lambda _url: redis)
    client, _agent = make_client(db)

    response = client.post(
        "/api/v1/assistant/telegram-chat",
        headers={"X-Telegram-Service-Secret": "test-telegram-secret"},
        json={"telegram_user_id": telegram_id, "message": "سلام"},
    )

    assert response.status_code == 401
    assert link_key not in redis.values
    assert f"okala:telegram:user:{user.id}" not in redis.values
    assert redis.closed is True
