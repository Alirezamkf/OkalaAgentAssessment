import json
from typing import Any, TypeVar

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.api.dependencies.llm_provider import get_llm_provider
from app.core.correlation import CORRELATION_ID_HEADER
from app.integrations.llm.errors import (
    LLMProviderConnectionError,
    LLMProviderTimeoutError,
)
from app.integrations.llm.protocol import LLMResult
from app.main import app
from app.schemas.hr_reporting import NaturalLanguageReportingOutput


OutputT = TypeVar("OutputT", bound=BaseModel)
SERVICE_SECRET = "hr-report-api-test-secret"
REQUEST = {
    "category": "exam_score_statistics",
    "result": {
        "state": "available",
        "data": {
            "eligible_finalized_score_count": 4,
            "average_score": 12.5,
            "minimum_score": 10,
            "maximum_score": 15,
        },
    },
}
SUCCESS = {
    "category": "exam_score_statistics",
    "result_state": "available",
    "explanation": "گزارش نمره: 4، 12.5، 10، 15.",
}


class FakeProvider:
    def __init__(self, output: Any = SUCCESS, error: Exception | None = None) -> None:
        self.output = output
        self.error = error
        self.calls: list[dict[str, object]] = []

    async def generate(
        self,
        prompt: str,
        *,
        response_model: type[OutputT],
        correlation_id: str | None = None,
    ) -> LLMResult[OutputT]:
        self.calls.append(
            {
                "prompt": prompt,
                "response_model": response_model,
                "correlation_id": correlation_id,
            }
        )
        if self.error is not None:
            raise self.error
        return LLMResult(
            output=self.output,
            provider="mock-provider",
            model="mock-model",
        )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AGENT_SERVICE_SHARED_SECRET", SERVICE_SECRET)
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def authorized_headers(**headers: str) -> dict[str, str]:
    return {"Authorization": f"AgentService {SERVICE_SECRET}", **headers}


@pytest.mark.parametrize(
    ("request_payload", "expected"),
    [
        (
            {
                "category": "attempt_counts_by_status",
                "result": {
                    "state": "available",
                    "data": {
                        "status_counts": [
                            {"status": status, "count": count}
                            for status, count in zip(
                                (
                                    "Not Started",
                                    "In Progress",
                                    "Submitted",
                                    "Timed Out",
                                    "Interrupted",
                                    "Cancelled",
                                ),
                                range(6),
                                strict=True,
                            )
                        ]
                    },
                },
            },
            {
                "category": "attempt_counts_by_status",
                "result_state": "available",
                "explanation": (
                    "وضعیت‌ها: Not Started 0، In Progress 1، Submitted 2، "
                    "Timed Out 3، Interrupted 4، Cancelled 5."
                ),
            },
        ),
        (
            REQUEST,
            SUCCESS,
        ),
        (
            {
                "category": "attempts_with_highest_event_count",
                "result": {
                    "state": "available",
                    "data": {
                        "maximum_recorded_event_count": 7,
                        "tied_attempt_count": 2,
                    },
                },
            },
            {
                "category": "attempts_with_highest_event_count",
                "result_state": "available",
                "explanation": "بیشترین رخداد 7 و تعداد تلاش‌های برابر 2 است.",
            },
        ),
        (
            {
                "category": "recording_completeness",
                "result": {
                    "state": "available",
                    "data": {
                        "recording_counts": [
                            {"status": "Complete", "count": 3},
                            {"status": "No Recording", "count": 0},
                            {"status": "Incomplete", "count": 2},
                        ]
                    },
                },
            },
            {
                "category": "recording_completeness",
                "result_state": "available",
                "explanation": (
                    "وضعیت ضبط: Complete 3، No Recording 0، Incomplete 2."
                ),
            },
        ),
    ],
)
def test_authenticated_reporting_request_returns_validated_output_and_correlation(
    client: TestClient,
    request_payload: dict[str, object],
    expected: dict[str, str],
) -> None:
    provider = FakeProvider(output=expected)
    app.dependency_overrides[get_llm_provider] = lambda: provider
    correlation_id = "hr-report-api-correlation"

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json=request_payload,
        headers=authorized_headers(**{CORRELATION_ID_HEADER: correlation_id}),
    )

    assert response.status_code == 200
    assert response.json() == expected
    assert response.headers[CORRELATION_ID_HEADER] == correlation_id
    assert len(provider.calls) == 1
    assert provider.calls[0]["response_model"] is NaturalLanguageReportingOutput
    assert provider.calls[0]["correlation_id"] == correlation_id
    prompt = str(provider.calls[0]["prompt"])
    marker = "Backend-calculated input (the only source of facts):\n"
    supplied = json.loads(prompt.split(marker, maxsplit=1)[1])
    assert supplied == request_payload
    assert set(supplied) == {"category", "result"}


def test_raw_hr_query_is_rejected_for_supported_category_before_provider_call(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = FakeProvider()
    app.dependency_overrides[get_llm_provider] = lambda: provider
    private_query = "private-original-hr-query-sentinel"

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json={**REQUEST, "query": private_query},
        headers=authorized_headers(),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_validation_error"
    assert private_query not in response.text
    assert private_query not in caplog.text
    assert provider.calls == []


def test_provider_unavailability_returns_safe_error_without_explanation(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_detail = "private-provider-connection-sentinel"
    provider = FakeProvider(error=LLMProviderConnectionError(private_detail))
    app.dependency_overrides[get_llm_provider] = lambda: provider

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json=REQUEST,
        headers=authorized_headers(),
    )

    assert response.status_code == 503
    body = response.json()
    assert body["error"] == {
        "code": "provider_connection_error",
        "message": "The AI provider is temporarily unavailable.",
    }
    assert "correlation_id" in body
    assert "explanation" not in body
    assert private_detail not in response.text
    assert private_detail not in caplog.text
    assert len(provider.calls) == 1


def test_provider_timeout_returns_safe_error_without_explanation(
    client: TestClient,
) -> None:
    provider = FakeProvider(error=LLMProviderTimeoutError())
    app.dependency_overrides[get_llm_provider] = lambda: provider

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json=REQUEST,
        headers=authorized_headers(),
    )

    assert response.status_code == 504
    assert response.json()["error"] == {
        "code": "provider_timeout",
        "message": "The AI provider request timed out.",
    }
    assert "explanation" not in response.json()
    assert len(provider.calls) == 1


def test_malformed_provider_output_returns_safe_error_without_text(
    client: TestClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    private_output = "private-fabricated-report-sentinel"
    provider = FakeProvider(
        {
            **SUCCESS,
            "explanation": f"گزارش نمره: 4، 12.4، 10، 15 و 99. {private_output}",
        }
    )
    app.dependency_overrides[get_llm_provider] = lambda: provider

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json=REQUEST,
        headers=authorized_headers(),
    )

    assert response.status_code == 502
    assert response.json()["error"] == {
        "code": "workflow_output_invalid",
        "message": "The AI provider returned an unusable result.",
    }
    assert "explanation" not in response.json()
    assert private_output not in response.text
    assert private_output not in caplog.text
    assert len(provider.calls) == 1


def test_unsupported_or_malformed_input_is_rejected_before_provider_call(
    client: TestClient,
) -> None:
    provider = FakeProvider()
    app.dependency_overrides[get_llm_provider] = lambda: provider
    private_query = "private-original-query-sentinel"

    response = client.post(
        "/api/v1/workflows/hr-reporting",
        json={
            "category": "unsupported",
            "query": private_query,
            "result": {"state": "empty"},
        },
        headers=authorized_headers(),
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "request_validation_error"
    assert private_query not in response.text
    assert provider.calls == []


def test_hr_reporting_endpoint_requires_backend_authentication(
    client: TestClient,
) -> None:
    provider = FakeProvider()
    app.dependency_overrides[get_llm_provider] = lambda: provider

    response = client.post("/api/v1/workflows/hr-reporting", json=REQUEST)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "agent_authentication_failed"
    assert provider.calls == []
