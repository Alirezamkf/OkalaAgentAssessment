"""API tests for the Issue #37 HR attempt event summary endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router, with only the database session and the Agent Service client replaced by
test doubles. The Agent is a real ``AgentServiceClient`` over
``httpx.MockTransport``, so the typed client errors come from the client itself
rather than from hand-written stubs. No test contacts a real Agent Service or an
LLM.

The SQLite schema mirrors the tables these tests touch. ``attempt_events`` and
``assessment_attempts`` use PostgreSQL-only types (``JSONB``, native enums), so
they are created with SQLite-compatible DDL, the same approach the Issue #35 and
#36 suites use.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder when the environment has
# not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.agent_client import (  # noqa: E402
    AGENT_SERVICE_CLIENT_STATE_KEY,
    get_agent_service_client,
)
from app.api.v1.hr_attempt_event_summary import router  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.integrations.agents.agent_client import AgentServiceClient  # noqa: E402
from app.integrations.agents.contracts import (  # noqa: E402
    EMPTY_EVENT_SUMMARY,
    AttemptEventType as WireAttemptEventType,
)
from app.models.user import User  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "CorrectHorseBatteryStaple1!"
SERVICE_SECRET = "agent-service-test-secret"
BASE = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
PERSIAN_SUMMARY = "دو رخداد به‌ترتیب زمانی ثبت شدند."
URL = "/api/v1/hr/attempts/{}/event-summary"

APPROVED_EVENT_VALUES = [
    "TabHidden",
    "CameraStopped",
    "ScreenShareStopped",
    "CopyAttempt",
    "PasteAttempt",
    "Reentered",
    "ConcurrentSessionBlocked",
    "Idle",
    "NetworkDisconnected",
    "NetworkRestored",
    "RecordingGap",
    "TabVisible",
]

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
    "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, status VARCHAR(32) NOT NULL DEFAULT 'Submitted', "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, started_at DATETIME, "
    "completed_at DATETIME, deadline_at DATETIME, current_question_position INTEGER, "
    "official_score NUMERIC(10, 2), max_score NUMERIC(10, 2), "
    "hr_decision VARCHAR(32) NOT NULL DEFAULT 'Unset', hr_decided_by_id INTEGER, "
    "hr_decision_updated_at DATETIME, active_session_id_hash VARCHAR(64), "
    "previous_session_id_hash VARCHAR(64), session_generation INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE attempt_events ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id INTEGER NOT NULL, "
    "event_type VARCHAR(64) NOT NULL, occurred_at DATETIME NOT NULL, "
    "duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}')",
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
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_hr(db: Session, username: str, role: HRRole) -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.commit()
    return user


def hr_token(db: Session, role: HRRole = HRRole.HR_ADMIN) -> str:
    user = make_hr(db, "hr.user", role)
    return issue_session(db, user.id).raw_token


def technical_token(db: Session) -> str:
    user = User(
        username="tech.user",
        password_hash=hash_password(PASSWORD),
        first_name="Technical User",
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name="Technical User",
    )
    db.add(user)
    db.flush()
    token = issue_session(db, user.id).raw_token
    db.commit()
    return token


def make_attempt(db: Session, attempt_id: int = 1) -> int:
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, deadline_at) "
            "VALUES (:id, 1, 1, 1, '2026-12-01 10:00:00')"
        ),
        {"id": attempt_id},
    )
    db.commit()
    return attempt_id


def add_event(
    db: Session,
    attempt_id: int,
    event_type: str,
    occurred_at: datetime,
    duration_seconds: int | None = None,
    metadata: dict | None = None,
) -> None:
    db.execute(
        text(
            "INSERT INTO attempt_events "
            "(attempt_id, event_type, occurred_at, duration_seconds, event_metadata) "
            "VALUES (:attempt_id, :event_type, :occurred_at, :duration, :metadata)"
        ),
        {
            "attempt_id": attempt_id,
            "event_type": event_type,
            "occurred_at": occurred_at.strftime("%Y-%m-%d %H:%M:%S.%f"),
            "duration": duration_seconds,
            "metadata": json.dumps(metadata or {}),
        },
    )
    db.commit()


def seed_two_events(db: Session, attempt_id: int = 1) -> int:
    make_attempt(db, attempt_id)
    add_event(db, attempt_id, "TabHidden", BASE, None)
    add_event(db, attempt_id, "TabVisible", BASE + timedelta(seconds=4), 0)
    return attempt_id


def make_client(handler, *, secret: SecretStr | None = SecretStr(SERVICE_SECRET)):
    return AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001/",
        shared_secret=secret,
    )


def echo_success(captured: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if captured is not None:
            captured["body"] = body
        return httpx.Response(
            200,
            json={
                "status": "success",
                "summary": PERSIAN_SUMMARY,
                "events": body["events"],
            },
        )

    return handler


def insufficient(captured: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if captured is not None:
            captured["body"] = body
        return httpx.Response(
            200,
            json={
                "status": "insufficient_data",
                "summary": None,
                "events": body["events"],
            },
        )

    return handler


class _ForbiddenClient:
    """Client stand-in that fails the test if the Agent is contacted at all."""

    async def summarize_attempt_events(self, _payload):  # pragma: no cover - guard
        raise AssertionError("Agent Service must not be called for this request")


def build_app(db: Session, client) -> FastAPI:
    """Assemble the production router with test doubles for db and client."""

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service_client] = lambda: client
    return app


@pytest.fixture
def client_factory(db):
    created: list[TestClient] = []

    def build(agent_client) -> TestClient:
        app = build_app(db, agent_client)
        test_client = TestClient(app)
        created.append(test_client)
        return test_client

    try:
        yield build
    finally:
        for test_client in created:
            test_client.close()


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Authorized access: every HR role
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_every_hr_role_may_read_a_summary(db, client_factory, role):
    token = hr_token(db, role)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success()))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["summary"] == PERSIAN_SUMMARY
    assert [event["event_type"] for event in body["events"]] == [
        "TabHidden",
        "TabVisible",
    ]


def test_response_contains_only_the_approved_fields(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success()))

    body = client.get(URL.format(attempt_id), headers=auth(token)).json()

    assert set(body) == {"status", "summary", "events"}
    for record in body["events"]:
        assert set(record) == {"event_type", "occurred_at", "duration_seconds"}


# ---------------------------------------------------------------------------
# Excluded identities
# ---------------------------------------------------------------------------


def test_technical_support_token_is_rejected(db, client_factory):
    token = technical_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_candidate_session_is_rejected_before_agent_service_call(db, client_factory):
    candidate = User(
        username="candidate.user",
        password_hash=hash_password(PASSWORD),
        first_name="Candidate",
        last_name="User",
        position="Candidate",
        role="candidate",
    )
    db.add(candidate)
    db.flush()
    token = issue_session(db, candidate.id).raw_token
    db.commit()
    attempt_id = seed_two_events(db)
    agent_calls: list[object] = []

    class _TrackingAgentClient:
        async def summarize_attempt_events(self, payload):
            agent_calls.append(payload)

    client = client_factory(_TrackingAgentClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}
    assert agent_calls == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": ""},
        {"Authorization": "Bearer"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer not-a-real-token"},
        {"Authorization": "Bearer two words"},
    ],
)
def test_missing_or_malformed_credentials_are_401(db, client_factory, headers):
    attempt_id = seed_two_events(db)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_revoked_session_is_401(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    db.execute(text("UPDATE user_sessions SET revoked_at = '2026-11-30 09:00:00'"))
    db.commit()
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 401


def test_expired_session_is_401(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    db.execute(text("UPDATE user_sessions SET expires_at = '2020-01-01 00:00:00'"))
    db.commit()
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# Attempt existence
# ---------------------------------------------------------------------------


def test_nonexistent_attempt_is_404_not_an_empty_summary(db, client_factory):
    token = hr_token(db)
    make_attempt(db, 1)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(999), headers=auth(token))

    assert response.status_code == 404
    assert response.json() == {"detail": "Attempt not found"}


def test_nonexistent_attempt_never_reaches_the_agent(db, client_factory):
    token = hr_token(db)
    make_attempt(db, 1)
    contacted: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover - guard
        contacted.append(1)
        return httpx.Response(200, json={})

    client = client_factory(make_client(handler))

    assert client.get(URL.format(999), headers=auth(token)).status_code == 404
    assert contacted == []


def test_existence_check_runs_before_authorization_of_the_attempt(db, client_factory):
    # The 404 is decided from the attempt row alone, so it is returned even when
    # the Agent Service is entirely unusable.
    token = hr_token(db)
    client = client_factory(make_client(echo_success(), secret=None))

    assert client.get(URL.format(12345), headers=auth(token)).status_code == 404


# ---------------------------------------------------------------------------
# Contract outcomes that are not errors
# ---------------------------------------------------------------------------


def test_attempt_with_no_events_returns_the_empty_contract_outcome(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    assert response.json() == {
        "status": "empty",
        "summary": EMPTY_EVENT_SUMMARY,
        "events": [],
    }


def test_no_events_outcome_does_not_require_a_configured_agent(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    client = client_factory(make_client(echo_success(), secret=None))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    assert response.json()["status"] == "empty"


def test_insufficient_data_is_a_200_contract_outcome(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(db, attempt_id, "TabHidden", BASE, None)
    client = client_factory(make_client(insufficient()))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "insufficient_data"
    assert body["summary"] is None
    assert len(body["events"]) == 1
    assert body["events"][0]["event_type"] == "TabHidden"


# ---------------------------------------------------------------------------
# Agent failures map to controlled HTTP errors
# ---------------------------------------------------------------------------


def _raise(error: Exception):
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


def test_agent_connection_failure_is_503(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(
        make_client(_raise(httpx.ConnectError("refused", request=None)))
    )

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 503
    assert response.json() == {"detail": "Agent Service is unavailable."}


def test_agent_timeout_is_504(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(
        make_client(_raise(httpx.ReadTimeout("slow", request=None)))
    )

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 504
    assert response.json() == {"detail": "Agent Service request timed out."}


def test_unconfigured_agent_credential_is_503(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success(), secret=None))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 503
    assert response.json() == {"detail": "Agent Service is unavailable."}


def test_invalid_agent_response_is_502(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)

    def handler(_request: httpx.Request) -> httpx.Response:
        # Drops the source events, so the contract correspondence check fails.
        return httpx.Response(
            200,
            json={"status": "success", "summary": PERSIAN_SUMMARY, "events": []},
        )

    client = client_factory(make_client(handler))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 502
    assert response.json() == {
        "detail": "Agent Service returned an invalid response."
    }


def test_agent_http_error_is_502(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(
        make_client(lambda _request: httpx.Response(503, json={"detail": "down"}))
    )

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 502
    assert response.json() == {
        "detail": "Agent Service could not complete the request."
    }


def test_corrupt_stored_event_type_is_a_safe_500(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(db, attempt_id, "BogusEvent", BASE, None)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 500
    assert response.json() == {"detail": "Event data could not be read"}


def test_negative_duration_is_a_safe_500(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(db, attempt_id, "RecordingGap", BASE, -5)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 500
    assert response.json() == {"detail": "Event data could not be read"}


@pytest.mark.parametrize(
    "status_code,detail",
    [
        (503, "Agent Service is unavailable."),
        (504, "Agent Service request timed out."),
        (502, "Agent Service returned an invalid response."),
        (500, "Event data could not be read"),
    ],
)
def test_error_bodies_leak_no_internals(db, client_factory, status_code, detail):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    if status_code == 500:
        add_event(db, attempt_id, "BogusEvent", BASE, None)
        agent_client = _ForbiddenClient()
    elif status_code == 503:
        agent_client = make_client(
            _raise(httpx.ConnectError("refused", request=None))
        )
    elif status_code == 504:
        agent_client = make_client(_raise(httpx.ReadTimeout("slow", request=None)))
    else:
        agent_client = make_client(
            lambda _request: httpx.Response(
                200, json={"status": "success", "summary": "x", "events": []}
            )
        )
    client = client_factory(agent_client)

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == status_code
    assert response.json() == {"detail": detail}
    serialized = response.text
    for prohibited in (
        "Traceback",
        "sqlalchemy",
        "SELECT",
        "attempt_events",
        "agent-service-test-secret",
        "Authorization",
        "prompt",
        "httpx",
        "127.0.0.1",
        "agent-service:8001",
    ):
        assert prohibited not in serialized


# ---------------------------------------------------------------------------
# Raw events survive an AI failure
# ---------------------------------------------------------------------------


def test_raw_events_remain_intact_after_an_agent_failure(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    before = db.execute(
        text(
            "SELECT event_type, occurred_at, duration_seconds "
            "FROM attempt_events WHERE attempt_id = :id ORDER BY occurred_at, id"
        ),
        {"id": attempt_id},
    ).all()
    client = client_factory(
        make_client(_raise(httpx.ConnectError("refused", request=None)))
    )

    assert client.get(URL.format(attempt_id), headers=auth(token)).status_code == 503

    after = db.execute(
        text(
            "SELECT event_type, occurred_at, duration_seconds "
            "FROM attempt_events WHERE attempt_id = :id ORDER BY occurred_at, id"
        ),
        {"id": attempt_id},
    ).all()
    assert after == before
    assert len(after) == 2


def test_successful_request_does_not_mutate_or_persist_anything(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success()))

    assert client.get(URL.format(attempt_id), headers=auth(token)).status_code == 200

    assert db.execute(text("SELECT COUNT(*) FROM attempt_events")).scalar() == 2
    assert db.execute(text("SELECT COUNT(*) FROM assessment_attempts")).scalar() == 1
    tables = db.execute(
        text("SELECT name FROM sqlite_master WHERE type='table'")
    ).scalars().all()
    assert not [name for name in tables if "summar" in name.lower()]


def test_repeated_requests_are_not_served_from_a_cache(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        body = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "summary": PERSIAN_SUMMARY,
                "events": body["events"],
            },
        )

    client = client_factory(make_client(handler))

    assert client.get(URL.format(attempt_id), headers=auth(token)).status_code == 200
    assert client.get(URL.format(attempt_id), headers=auth(token)).status_code == 200
    assert len(calls) == 2


# ---------------------------------------------------------------------------
# Payload boundary
# ---------------------------------------------------------------------------


def test_only_approved_event_fields_reach_the_agent(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(
        db,
        attempt_id,
        "RecordingGap",
        BASE,
        15,
        metadata={"recording_path": "/secret/gap.webm", "reason": "network"},
    )
    add_event(db, attempt_id, "TabHidden", BASE + timedelta(seconds=1), None)
    captured: dict = {}
    client = client_factory(make_client(echo_success(captured)))

    assert client.get(URL.format(attempt_id), headers=auth(token)).status_code == 200

    assert set(captured["body"]) == {"events"}
    for record in captured["body"]["events"]:
        assert set(record) == {"event_type", "occurred_at", "duration_seconds"}
    serialized = json.dumps(captured["body"])
    for prohibited in (
        "attempt_id",
        "candidate",
        "email",
        "phone",
        "question",
        "answer_key",
        "event_metadata",
        "recording_path",
        "/secret/gap.webm",
    ):
        assert prohibited not in serialized


def test_ordering_timestamps_and_durations_survive_the_endpoint(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(db, attempt_id, "NetworkRestored", BASE + timedelta(minutes=3), None)
    add_event(db, attempt_id, "RecordingGap", BASE + timedelta(minutes=1), 5)
    add_event(db, attempt_id, "Idle", BASE + timedelta(minutes=2), 0)
    client = client_factory(make_client(echo_success()))

    body = client.get(URL.format(attempt_id), headers=auth(token)).json()

    assert [event["event_type"] for event in body["events"]] == [
        "RecordingGap",
        "Idle",
        "NetworkRestored",
    ]
    assert [event["duration_seconds"] for event in body["events"]] == [5, 0, None]
    assert [event["occurred_at"] for event in body["events"]] == [
        "2026-11-30T10:01:00+00:00",
        "2026-11-30T10:02:00+00:00",
        "2026-11-30T10:03:00+00:00",
    ]


def test_tab_hidden_and_tab_visible_stay_distinct(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success()))

    body = client.get(URL.format(attempt_id), headers=auth(token)).json()

    types = [event["event_type"] for event in body["events"]]
    assert types == ["TabHidden", "TabVisible"]
    assert types[0] != types[1]


# ---------------------------------------------------------------------------
# Cache-Control: a summary is never stored by anyone
# ---------------------------------------------------------------------------


def test_success_outcome_forbids_caching(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    client = client_factory(make_client(echo_success()))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert response.headers["Cache-Control"] == "no-store"


def test_empty_outcome_forbids_caching(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    client = client_factory(_ForbiddenClient())

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    assert response.json()["status"] == "empty"
    assert response.headers["Cache-Control"] == "no-store"


def test_insufficient_data_outcome_forbids_caching(db, client_factory):
    token = hr_token(db)
    attempt_id = make_attempt(db, 1)
    add_event(db, attempt_id, "TabHidden", BASE, None)
    client = client_factory(make_client(insufficient()))

    response = client.get(URL.format(attempt_id), headers=auth(token))

    assert response.status_code == 200
    assert response.json()["status"] == "insufficient_data"
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("status_code", [401, 404, 500, 502, 503, 504])
def test_error_responses_are_not_given_the_success_header(
    db, client_factory, status_code
):
    # The header belongs to the success path only; an error carries no summary.
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    if status_code == 401:
        client = client_factory(_ForbiddenClient())
        headers = auth("not-a-real-token")
    elif status_code == 404:
        client = client_factory(_ForbiddenClient())
        headers = auth(token)
        attempt_id = 999
    elif status_code == 500:
        add_event(db, attempt_id, "BogusEvent", BASE, None)
        client = client_factory(_ForbiddenClient())
        headers = auth(token)
    elif status_code == 503:
        client = client_factory(
            make_client(_raise(httpx.ConnectError("refused", request=None)))
        )
        headers = auth(token)
    elif status_code == 504:
        client = client_factory(
            make_client(_raise(httpx.ReadTimeout("slow", request=None)))
        )
        headers = auth(token)
    else:
        client = client_factory(
            make_client(
                lambda _request: httpx.Response(
                    200, json={"status": "success", "summary": "x", "events": []}
                )
            )
        )
        headers = auth(token)

    response = client.get(URL.format(attempt_id), headers=headers)

    assert response.status_code == status_code
    assert "no-store" not in response.headers.get("Cache-Control", "")


# ---------------------------------------------------------------------------
# Client lifecycle
# ---------------------------------------------------------------------------


def test_one_client_instance_serves_every_request(db, client_factory):
    token = hr_token(db)
    attempt_id = seed_two_events(db)
    seen: list[int] = []
    agent_client = make_client(echo_success())

    def dependency():
        seen.append(id(agent_client))
        return agent_client

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_agent_service_client] = dependency
    try:
        with TestClient(app) as client:
            assert (
                client.get(URL.format(attempt_id), headers=auth(token)).status_code
                == 200
            )
            assert (
                client.get(URL.format(attempt_id), headers=auth(token)).status_code
                == 200
            )
    finally:
        # This test builds its own client rather than using client_factory, so it
        # owns the close as well.
        asyncio.run(agent_client.aclose())

    assert len(set(seen)) == 1


def test_lifespan_installs_and_closes_the_client(monkeypatch):
    from app import main as main_module

    created: list[object] = []

    class RecordingClient:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    real_client = RecordingClient()

    def fake_from_settings(transport=None):
        created.append(real_client)
        return real_client

    monkeypatch.setattr(
        AgentServiceClient, "from_settings", classmethod(lambda cls, transport=None: fake_from_settings(transport))
    )

    app = main_module.app
    with TestClient(app):
        assert getattr(app.state, AGENT_SERVICE_CLIENT_STATE_KEY) is real_client
        assert real_client.closed is False

    assert real_client.closed is True
    assert len(created) == 1


def test_dependency_rejects_an_unwired_application():
    from app.api.dependencies.agent_client import get_agent_service_client as dependency

    class _Request:
        class app:  # noqa: N801 - minimal stand-in for Request.app
            state = type("state", (), {})()

    with pytest.raises(RuntimeError):
        dependency(_Request())


def test_contract_enum_values_are_unchanged():
    # Guards against this issue quietly altering the shared Agent contract.
    assert [member.value for member in WireAttemptEventType] == APPROVED_EVENT_VALUES
