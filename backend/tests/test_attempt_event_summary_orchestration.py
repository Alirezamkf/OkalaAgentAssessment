"""Focused tests for the Issue #36 attempt event summary orchestration.

The orchestration is exercised against an in-memory SQLite table that mirrors
``attempt_events`` and a real ``AgentServiceClient`` backed by
``httpx.MockTransport``, so the typed client errors are produced by the actual
client rather than by a hand-written stub. No test contacts a real Agent Service
or an LLM.

Async tests use ``asyncio.run`` because the Backend suite does not install
``pytest-asyncio``; this follows ``test_agent_client_auth``.
"""

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder only when the environment
# has not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.integrations.agents.agent_client import (  # noqa: E402
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.integrations.agents.contracts import (  # noqa: E402
    EMPTY_EVENT_SUMMARY,
    AttemptEventSummaryResponse,
    AttemptEventSummaryStatus,
    AttemptEventType as WireAttemptEventType,
)
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.services import attempt_event_summary as orchestration  # noqa: E402
from app.services.attempt_event_provider import (  # noqa: E402
    InvalidAttemptEventDurationError,
    UnknownAttemptEventTypeError,
    load_attempt_event_summary_request,
)
from app.services.attempt_event_summary import summarize_attempt_events  # noqa: E402

SERVICE_SECRET = "agent-service-test-secret"
BASE = datetime(2026, 11, 30, 10, 0, 0, tzinfo=timezone.utc)
APPROVED_RECORD_FIELDS = {"event_type", "occurred_at", "duration_seconds"}
PERSIAN_SUMMARY = "دو رخداد به‌ترتیب زمانی ثبت شدند."

APPROVED_VALUES = [member.value for member in AttemptEventType]

# Mirrors attempt_events columns and constraints, with a SQLite-compatible
# event-type CHECK standing in for the PostgreSQL native enum.
DDL = """
CREATE TABLE attempt_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    attempt_id INTEGER NOT NULL,
    event_type VARCHAR(24) NOT NULL,
    occurred_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
    duration_seconds INTEGER,
    event_metadata TEXT NOT NULL DEFAULT '{}',
    CONSTRAINT ck_attempt_events_duration_seconds_non_negative
        CHECK (duration_seconds IS NULL OR duration_seconds >= 0),
    CONSTRAINT ck_attempt_events_event_type_allowed
        CHECK (event_type IN (%(values)s))
)
""" % {"values": ", ".join("'{}'".format(value) for value in APPROVED_VALUES)}


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(DDL)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _add(db: Session, attempt_id: int, event_type, occurred_at, duration_seconds=None, metadata=None):
    db.add(
        AttemptEvent(
            attempt_id=attempt_id,
            event_type=event_type,
            occurred_at=occurred_at,
            duration_seconds=duration_seconds,
            event_metadata=metadata or {},
        )
    )


def _seed_two_events(db: Session, attempt_id: int = 1) -> None:
    _add(db, attempt_id, AttemptEventType.TAB_HIDDEN, BASE, None)
    _add(db, attempt_id, AttemptEventType.TAB_VISIBLE, BASE + timedelta(seconds=4), 0)
    db.commit()


def make_client(handler, *, secret: SecretStr | None = SecretStr(SERVICE_SECRET)) -> AgentServiceClient:
    return AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service:8001/",
        shared_secret=secret,
    )


def echo_success_handler(captured: dict | None = None):
    """Return an Agent response that preserves the posted events exactly."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if captured is not None:
            captured["body"] = body
            captured["headers"] = dict(request.headers)
        return httpx.Response(
            200,
            json={
                "status": "success",
                "summary": PERSIAN_SUMMARY,
                "events": body["events"],
            },
        )

    return handler


def insufficient_handler(captured: dict | None = None):
    """Return the deterministic insufficient-data outcome for one event."""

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
        raise AssertionError("Agent Service must not be called for an empty attempt")


# ---------------------------------------------------------------------------
# Success path
# ---------------------------------------------------------------------------


def test_two_events_are_summarized_through_the_agent_client(session):
    _seed_two_events(session)
    captured: dict = {}
    client = make_client(echo_success_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    result = asyncio.run(run())

    assert isinstance(result, AttemptEventSummaryResponse)
    assert result.status is AttemptEventSummaryStatus.SUCCESS
    assert result.summary == PERSIAN_SUMMARY
    assert [event.event_type for event in result.events] == [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.TAB_VISIBLE,
    ]
    assert captured["body"]["events"]


def test_provider_receives_the_exact_attempt_id(monkeypatch):
    seen: list[int] = []
    sentinel = orchestration.AttemptEventSummaryResponse(
        status=AttemptEventSummaryStatus.EMPTY,
        summary=EMPTY_EVENT_SUMMARY,
        events=[],
    )

    def fake_provider(_db, attempt_id):
        seen.append(attempt_id)
        return sentinel.model_copy(update={"events": []})

    monkeypatch.setattr(
        orchestration, "load_attempt_event_summary_request", fake_provider
    )

    asyncio.run(summarize_attempt_events(None, 4242, client=_ForbiddenClient()))

    assert seen == [4242]


# ---------------------------------------------------------------------------
# Empty outcome: local, deterministic, no Agent call
# ---------------------------------------------------------------------------


def test_attempt_with_no_events_returns_the_exact_empty_response(session):
    result = asyncio.run(
        summarize_attempt_events(session, 1, client=_ForbiddenClient())
    )

    assert result.status is AttemptEventSummaryStatus.EMPTY
    assert result.summary == EMPTY_EVENT_SUMMARY
    assert result.events == []
    assert result.model_dump(mode="json") == {
        "status": "empty",
        "summary": EMPTY_EVENT_SUMMARY,
        "events": [],
    }


def test_unknown_attempt_returns_the_empty_response_without_calling_the_agent(session):
    _seed_two_events(session, attempt_id=1)

    result = asyncio.run(
        summarize_attempt_events(session, 999, client=_ForbiddenClient())
    )

    assert result.status is AttemptEventSummaryStatus.EMPTY
    assert result.events == []


def test_empty_outcome_does_not_require_a_configured_agent(session):
    # No shared secret: the client would raise if it were ever used.
    client = make_client(echo_success_handler(), secret=None)

    result = asyncio.run(summarize_attempt_events(session, 1, client=client))

    assert result.status is AttemptEventSummaryStatus.EMPTY


# ---------------------------------------------------------------------------
# Insufficient data: delegated, not re-implemented
# ---------------------------------------------------------------------------


def test_one_event_is_delegated_and_insufficient_data_is_returned_unchanged(session):
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE, None)
    session.commit()
    captured: dict = {}
    client = make_client(insufficient_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    result = asyncio.run(run())

    # The Backend did not decide this: the Agent was asked and answered.
    assert captured["body"]["events"] == [
        {
            "event_type": "TabHidden",
            "occurred_at": "2026-11-30T10:00:00+00:00",
            "duration_seconds": None,
        }
    ]
    assert result.status is AttemptEventSummaryStatus.INSUFFICIENT_DATA
    assert result.summary is None
    assert len(result.events) == 1
    assert result.events[0].event_type is WireAttemptEventType.TAB_HIDDEN


# ---------------------------------------------------------------------------
# Payload boundary and fidelity
# ---------------------------------------------------------------------------


def test_payload_contains_only_the_approved_event_fields(session):
    _add(
        session,
        1,
        AttemptEventType.RECORDING_GAP,
        BASE,
        15,
        metadata={"recording_path": "/secret/gap.webm", "reason": "network"},
    )
    _add(session, 1, AttemptEventType.IDLE, BASE + timedelta(seconds=1), 0)
    session.commit()
    captured: dict = {}
    client = make_client(echo_success_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    asyncio.run(run())

    assert set(captured["body"]) == {"events"}
    for record in captured["body"]["events"]:
        assert set(record) == APPROVED_RECORD_FIELDS


def test_no_sensitive_or_unrelated_fields_are_sent_to_the_agent(session):
    _add(
        session,
        1,
        AttemptEventType.RECORDING_GAP,
        BASE,
        15,
        metadata={"recording_path": "/secret/gap.webm"},
    )
    _add(session, 1, AttemptEventType.TAB_HIDDEN, BASE + timedelta(seconds=1), None)
    session.commit()
    captured: dict = {}
    client = make_client(echo_success_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    asyncio.run(run())

    # Structural check first: no identifier key may appear at any level.
    assert set(captured["body"]) == {"events"}
    for record in captured["body"]["events"]:
        assert set(record) == APPROVED_RECORD_FIELDS

    # Then a text scan for the distinctive values. ``id`` is matched as a whole
    # key above rather than as a substring, because "TabHidden" contains "id".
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


def test_ordering_timestamps_and_durations_are_preserved(session):
    _add(session, 1, AttemptEventType.NETWORK_RESTORED, BASE + timedelta(minutes=3))
    _add(session, 1, AttemptEventType.RECORDING_GAP, BASE + timedelta(minutes=1), 5)
    _add(session, 1, AttemptEventType.IDLE, BASE + timedelta(minutes=2), 0)
    session.commit()
    captured: dict = {}
    client = make_client(echo_success_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    result = asyncio.run(run())

    assert [event.event_type for event in result.events] == [
        WireAttemptEventType.RECORDING_GAP,
        WireAttemptEventType.IDLE,
        WireAttemptEventType.NETWORK_RESTORED,
    ]
    assert [event.duration_seconds for event in result.events] == [5, 0, None]
    assert [record["occurred_at"] for record in captured["body"]["events"]] == [
        "2026-11-30T10:01:00+00:00",
        "2026-11-30T10:02:00+00:00",
        "2026-11-30T10:03:00+00:00",
    ]


def test_tab_hidden_and_tab_visible_remain_distinct(session):
    _seed_two_events(session)
    captured: dict = {}
    client = make_client(echo_success_handler(captured))

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    result = asyncio.run(run())

    sent = [record["event_type"] for record in captured["body"]["events"]]
    assert sent == ["TabHidden", "TabVisible"]
    received = [event.event_type for event in result.events]
    assert received == [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.TAB_VISIBLE,
    ]
    assert received[0] is not received[1]


# ---------------------------------------------------------------------------
# Agent failure propagation: no fabricated summary
# ---------------------------------------------------------------------------


def test_invalid_agent_response_raises_the_typed_response_error(session):
    _seed_two_events(session)

    def handler(_request: httpx.Request) -> httpx.Response:
        # Drops the source events, so the contract correspondence check fails.
        return httpx.Response(
            200,
            json={"status": "success", "summary": PERSIAN_SUMMARY, "events": []},
        )

    client = make_client(handler)

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    with pytest.raises(AgentServiceResponseError):
        asyncio.run(run())


def test_connection_failure_raises_the_typed_unavailable_error(session):
    _seed_two_events(session)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = make_client(handler)

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    with pytest.raises(AgentServiceUnavailableError):
        asyncio.run(run())


def test_timeout_raises_the_typed_timeout_error(session):
    _seed_two_events(session)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = make_client(handler)

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    with pytest.raises(AgentServiceTimeoutError):
        asyncio.run(run())


def test_missing_agent_credential_raises_before_transport(session):
    _seed_two_events(session)
    contacted: list[int] = []

    def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover - guard
        contacted.append(1)
        return httpx.Response(200, json={})

    client = make_client(handler, secret=None)

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    with pytest.raises(AgentServiceAuthenticationNotConfiguredError):
        asyncio.run(run())
    assert contacted == []


def test_provider_error_propagates_without_creating_a_summary(session):
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text(
            "INSERT INTO attempt_events (attempt_id, event_type, occurred_at, duration_seconds) "
            "VALUES (1, 'RecordingGap', '2026-11-30 10:00:00.000000', -5)"
        )
    )
    session.commit()

    with pytest.raises(InvalidAttemptEventDurationError):
        asyncio.run(
            summarize_attempt_events(session, 1, client=_ForbiddenClient())
        )


def test_unknown_event_type_propagates_without_creating_a_summary(session):
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text(
            "INSERT INTO attempt_events (attempt_id, event_type, occurred_at) "
            "VALUES (1, 'BogusEvent', '2026-11-30 10:00:00.000000')"
        )
    )
    session.commit()

    with pytest.raises(UnknownAttemptEventTypeError):
        asyncio.run(
            summarize_attempt_events(session, 1, client=_ForbiddenClient())
        )


# ---------------------------------------------------------------------------
# Failure isolation and no persistence
# ---------------------------------------------------------------------------


def test_raw_events_remain_retrievable_after_an_agent_failure(session):
    _seed_two_events(session)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = make_client(handler)

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    with pytest.raises(AgentServiceUnavailableError):
        asyncio.run(run())

    # AI-FR-03: the raw event list is untouched and still available.
    recovered = load_attempt_event_summary_request(session, 1)
    assert [event.event_type for event in recovered.events] == [
        WireAttemptEventType.TAB_HIDDEN,
        WireAttemptEventType.TAB_VISIBLE,
    ]
    assert [event.duration_seconds for event in recovered.events] == [None, 0]


def test_successful_orchestration_does_not_mutate_the_database(session):
    _seed_two_events(session)
    client = make_client(echo_success_handler())

    async def run():
        async with client:
            return await summarize_attempt_events(session, 1, client=client)

    asyncio.run(run())

    assert len(session.new) == 0
    assert len(session.dirty) == 0
    assert len(session.deleted) == 0
    # Nothing was written: the same two rows are still the only events.
    assert session.execute(text("SELECT COUNT(*) FROM attempt_events")).scalar() == 2


def test_summary_is_not_persisted_or_cached(session):
    _seed_two_events(session)
    client = make_client(echo_success_handler())

    async def run():
        # One client lifetime, two orchestration calls: the client is closed
        # once, so a second call cannot be explained by a reopened transport.
        async with client:
            first = await summarize_attempt_events(session, 1, client=client)
            second = await summarize_attempt_events(session, 1, client=client)
            return first, second

    first, second = asyncio.run(run())

    # Two independent results: no cache between them.
    assert first == second
    tables = session.execute(
        text("SELECT name FROM sqlite_master WHERE type='table'")
    ).scalars().all()
    assert not [name for name in tables if "summar" in name.lower()]


def test_each_call_contacts_the_agent_independently(session):
    # A cached implementation would answer the second call without a request.
    _seed_two_events(session)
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

    client = make_client(handler)

    async def run():
        async with client:
            await summarize_attempt_events(session, 1, client=client)
            await summarize_attempt_events(session, 1, client=client)

    asyncio.run(run())

    assert len(calls) == 2


# ---------------------------------------------------------------------------
# No direct AI dependency in the Backend
# ---------------------------------------------------------------------------


def test_orchestrator_does_not_import_an_llm_provider():
    source = (
        orchestration.__file__
        and open(orchestration.__file__, encoding="utf-8").read()
    )

    for forbidden in (
        "openai",
        "anthropic",
        "LLMProvider",
        "OpenAICompatibleProvider",
        "build_attempt_event_summary_prompt",
        "provider.generate",
    ):
        assert forbidden not in source

    # The only Agent-facing dependency is the injected client type.
    assert "AgentServiceClient" in source
