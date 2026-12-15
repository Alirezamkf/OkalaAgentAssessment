"""Assistant chat API and workflow tests with a mocked LLM provider."""

import asyncio

from fastapi.testclient import TestClient
import pytest

from app.api.dependencies.llm_provider import get_llm_provider
from app.main import app
from app.integrations.llm.errors import LLMProviderError
from app.integrations.llm.protocol import LLMResult
from app.schemas.assistant_chat import AssistantChatOutput


class FakeProvider:
    def __init__(self, *, output=None, error=None):
        self.output = output
        self.error = error
        self.calls = []

    async def generate(self, prompt, *, response_model, correlation_id=None):
        self.calls.append((prompt, response_model, correlation_id))
        if self.error:
            raise self.error
        value = self.output if self.output is not None else response_model(answer="Hello")
        return LLMResult(output=value, provider="mock", model="mock-model")


@pytest.fixture
def api(monkeypatch):
    provider = FakeProvider()
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", "assistant-chat-test-secret")
    app.dependency_overrides[get_llm_provider] = lambda: provider
    try:
        with TestClient(
            app,
            headers={"Authorization": "AgentService assistant-chat-test-secret"},
            raise_server_exceptions=False,
        ) as client:
            yield client, provider
    finally:
        app.dependency_overrides.pop(get_llm_provider, None)


def test_valid_message_returns_answer(api):
    client, provider = api
    response = client.post("/api/v1/workflows/assistant-chat", json={"message": "Hello"})
    assert response.status_code == 200
    assert response.json() == {"answer": "Hello"}
    assert "Hello" in provider.calls[0][0]
    assert provider.calls[0][1] is AssistantChatOutput


@pytest.mark.parametrize("message", ["", "   ", "x" * 8001])
def test_blank_or_oversized_message_is_rejected_without_provider_call(api, message):
    client, provider = api
    response = client.post("/api/v1/workflows/assistant-chat", json={"message": message})
    assert response.status_code == 422
    assert not provider.calls


@pytest.mark.parametrize("answer", ["", "   ", 1])
def test_empty_or_invalid_provider_output_is_controlled(api, answer):
    client, _provider = api
    app.dependency_overrides[get_llm_provider] = lambda: FakeProvider(output={"answer": answer})
    response = client.post("/api/v1/workflows/assistant-chat", json={"message": "Hello"})
    assert response.status_code == 500
    assert "Traceback" not in response.text


def test_provider_failure_uses_safe_error_envelope(api):
    client, _provider = api
    app.dependency_overrides[get_llm_provider] = lambda: FakeProvider(
        error=LLMProviderError("sensitive provider detail")
    )
    response = client.post("/api/v1/workflows/assistant-chat", json={"message": "Hello"})
    assert response.status_code == 503
    assert "sensitive provider detail" not in response.text
    assert "Traceback" not in response.text


def test_internal_workflow_failure_is_controlled(api):
    client, _provider = api
    app.dependency_overrides[get_llm_provider] = lambda: FakeProvider(
        error=RuntimeError("private stack detail")
    )
    response = client.post("/api/v1/workflows/assistant-chat", json={"message": "Hello"})
    assert response.status_code == 500
    assert "private stack detail" not in response.text
    assert "Traceback" not in response.text
