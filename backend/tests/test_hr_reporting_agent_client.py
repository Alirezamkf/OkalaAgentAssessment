"""Database-free contract tests for the AI-FR-04 Agent client."""

import asyncio
import importlib.util
import json
import logging
import os
from pathlib import Path
import sys

import httpx
import pytest
from pydantic import SecretStr

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.integrations.agents.agent_client import (  # noqa: E402
    HR_REPORTING_PATH,
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.integrations.agents.hr_reporting_contracts import (  # noqa: E402
    NaturalLanguageReportingInput as BackendReportingInput,
    ReportingOutputValidationError as BackendReportingOutputValidationError,
    validate_natural_language_reporting_output as validate_backend_reporting_output,
)

_AGENT_SCHEMA_PATH = (
    Path(__file__).resolve().parents[2]
    / "agents"
    / "agent_service"
    / "app"
    / "schemas"
    / "hr_reporting.py"
)
_AGENT_SCHEMA_SPEC = importlib.util.spec_from_file_location(
    "agent_hr_reporting_schema_for_parity_tests", _AGENT_SCHEMA_PATH
)
assert _AGENT_SCHEMA_SPEC is not None and _AGENT_SCHEMA_SPEC.loader is not None
AGENT_REPORTING_SCHEMA = importlib.util.module_from_spec(_AGENT_SCHEMA_SPEC)
sys.modules[_AGENT_SCHEMA_SPEC.name] = AGENT_REPORTING_SCHEMA
_AGENT_SCHEMA_SPEC.loader.exec_module(AGENT_REPORTING_SCHEMA)


SECRET = "backend-test-agent-shared-secret"
SCORE_REPORT = {
    "category": "exam_score_statistics",
    "result": {
        "state": "available",
        "data": {
            "eligible_finalized_score_count": 2,
            "average_score": 75,
            "minimum_score": 50,
            "maximum_score": 100,
        },
    },
}


def _cases():
    return [
        (
            {
                "category": "attempt_counts_by_status",
                "result": {
                    "state": "available",
                    "data": {
                        "status_counts": [
                            {"status": status, "count": index}
                            for index, status in enumerate(
                                ["Not Started", "In Progress", "Submitted", "Timed Out", "Interrupted", "Cancelled"]
                            )
                        ]
                    },
                },
            },
            "وضعیت‌ها: ۰، ۱، ۲، ۳، ۴، ۵.",
        ),
        (
            {
                "category": "exam_score_statistics",
                "result": {
                    "state": "available",
                    "data": {
                        "eligible_finalized_score_count": 3,
                        "average_score": 2.5,
                        "minimum_score": 1,
                        "maximum_score": 4,
                    },
                },
            },
            "تعداد ۳، میانگین ۲٫۵، کمینه ۱، بیشینه ۴.",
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
            "۷ رخداد برای ۲ تلاش ثبت شد.",
        ),
        (
            {
                "category": "recording_completeness",
                "result": {
                    "state": "available",
                    "data": {
                        "recording_counts": [
                            {"status": "Complete", "count": 5},
                            {"status": "No Recording", "count": 0},
                            {"status": "Incomplete", "count": 3},
                        ]
                    },
                },
            },
            "Complete: ۵، No Recording: ۰، Incomplete: ۳ مورد ثبت شد.",
        ),
    ]


def _empty_cases():
    return [
        {"category": category, "result": {"state": "empty"}}
        for category in (
            "attempt_counts_by_status",
            "attempts_with_highest_event_count",
            "recording_completeness",
        )
    ] + [
        {
            "category": "exam_score_statistics",
            "result": {"state": "empty", "eligible_finalized_score_count": 0},
        }
    ]


def _client(handler, *, secret=SecretStr(SECRET)):
    return AgentServiceClient(
        httpx.MockTransport(handler),
        base_url="http://agent-service.test/",
        shared_secret=secret,
    )


async def _call(client, payload):
    async with client:
        return await client.explain_hr_report(payload)


@pytest.mark.parametrize("payload,explanation", _cases())
def test_reporting_client_posts_exact_contract_and_validates_each_category(payload, explanation):
    captured = {}

    def handler(request):
        captured["url"] = str(request.url)
        captured["headers"] = dict(request.headers)
        captured["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "category": payload["category"],
                "result_state": payload["result"]["state"],
                "explanation": explanation,
            },
        )

    result = asyncio.run(_call(_client(handler), payload))

    assert captured["url"] == f"http://agent-service.test{HR_REPORTING_PATH}"
    assert set(captured["body"]) == {"category", "result"}
    assert captured["body"] == payload
    assert captured["headers"]["authorization"] == f"AgentService {SECRET}"
    assert result.category.value == payload["category"]
    assert result.result_state.value == payload["result"]["state"]
    assert result.explanation == explanation


def test_reporting_request_rejects_unapproved_fields_before_transport():
    called = False

    def handler(_request):
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    payload = _cases()[0][0] | {"original_query": "private query", "candidate_id": 17}
    with pytest.raises(ValueError, match="HR reporting request is invalid"):
        asyncio.run(_call(_client(handler), payload))
    assert not called


@pytest.mark.parametrize("payload", _empty_cases())
def test_reporting_client_preserves_valid_empty_result_state(payload):
    response = {
        "category": payload["category"],
        "result_state": "empty",
        "explanation": "برای این گزارش نتیجه‌ای در دسترس نیست.",
    }

    result = asyncio.run(
        _call(_client(lambda _request: httpx.Response(200, json=response)), payload)
    )

    assert result.category.value == payload["category"]
    assert result.result_state.value == "empty"


@pytest.mark.parametrize(
    "response",
    [
        {"category": "attempt_counts_by_status", "result_state": "available"},
        {
            "category": "exam_score_statistics",
            "result_state": "available",
            "explanation": "میانگین ۲ است.",
        },
        {
            "category": "attempt_counts_by_status",
            "result_state": "empty",
            "explanation": "نتیجه‌ای در دسترس نیست.",
        },
        {
            "category": "attempt_counts_by_status",
            "result_state": "available",
            "explanation": "No numbers are provided.",
        },
    ],
)
def test_malformed_or_inconsistent_reporting_response_is_safe(response):
    payload, _ = _cases()[0]

    with pytest.raises(AgentServiceResponseError) as error:
        asyncio.run(_call(_client(lambda _request: httpx.Response(200, json=response)), payload))

    assert str(error.value) == AgentServiceResponseError.message


def test_reporting_client_rejects_numerical_mismatch():
    payload, _ = _cases()[2]
    response = {
        "category": payload["category"],
        "result_state": "available",
        "explanation": "۸ رخداد برای ۲ تلاش ثبت شد.",
    }

    with pytest.raises(AgentServiceResponseError):
        asyncio.run(_call(_client(lambda _request: httpx.Response(200, json=response)), payload))


@pytest.mark.parametrize(
    "explanation",
    [
        "Maximum score: 100; Average score: 75; Minimum score: 50; تعداد نمره‌ها ۲.",
        "بیشینه: ۱۰۰؛ میانگین: ۷۵؛ کمینه: ۵۰؛ تعداد نمره‌ها ۲.",
    ],
)
def test_backend_and_agent_accept_reordered_labeled_score_facts_consistently(explanation):
    output = {
        "category": SCORE_REPORT["category"],
        "result_state": "available",
        "explanation": explanation,
    }
    backend_source = BackendReportingInput.model_validate(SCORE_REPORT)
    agent_source = AGENT_REPORTING_SCHEMA.NaturalLanguageReportingInput.model_validate(SCORE_REPORT)

    backend_result = validate_backend_reporting_output(output, backend_source)
    agent_result = AGENT_REPORTING_SCHEMA.validate_natural_language_reporting_output(output, agent_source)

    assert backend_result.explanation == agent_result.explanation == explanation


@pytest.mark.parametrize(
    "explanation",
    [
        "Maximum score: 50; Average score: 75; Minimum score: 100; تعداد نمره‌ها ۲.",
        "بیشینه: ۵۰؛ میانگین: ۷۵؛ کمینه: ۱۰۰؛ تعداد نمره‌ها ۲.",
    ],
)
def test_backend_and_agent_reject_values_attached_to_wrong_score_labels(explanation):
    output = {
        "category": SCORE_REPORT["category"],
        "result_state": "available",
        "explanation": explanation,
    }
    backend_source = BackendReportingInput.model_validate(SCORE_REPORT)
    agent_source = AGENT_REPORTING_SCHEMA.NaturalLanguageReportingInput.model_validate(SCORE_REPORT)

    with pytest.raises(BackendReportingOutputValidationError):
        validate_backend_reporting_output(output, backend_source)
    with pytest.raises(AGENT_REPORTING_SCHEMA.ReportingOutputValidationError):
        AGENT_REPORTING_SCHEMA.validate_natural_language_reporting_output(output, agent_source)


def test_reporting_client_maps_timeout_and_unavailable_service_safely():
    payload, _ = _cases()[0]

    def timeout(_request):
        raise httpx.ReadTimeout("private transport detail")

    def unavailable(_request):
        raise httpx.ConnectError("private transport detail")

    with pytest.raises(AgentServiceTimeoutError) as timeout_error:
        asyncio.run(_call(_client(timeout), payload))
    with pytest.raises(AgentServiceUnavailableError) as unavailable_error:
        asyncio.run(_call(_client(unavailable), payload))

    assert "private transport detail" not in str(timeout_error.value)
    assert "private transport detail" not in str(unavailable_error.value)


def test_reporting_client_maps_authentication_failure_without_details():
    payload, _ = _cases()[0]
    client = _client(lambda _request: httpx.Response(401, text="private auth response"))

    with pytest.raises(AgentServiceHTTPError) as error:
        asyncio.run(_call(client, payload))

    assert error.value.code == "agent_authentication_failed"
    assert "private auth response" not in str(error.value)


def test_reporting_client_rejects_missing_credentials_before_transport():
    payload, _ = _cases()[0]
    with pytest.raises(AgentServiceAuthenticationNotConfiguredError):
        asyncio.run(_call(_client(lambda _request: pytest.fail("transport must not run"), secret=None), payload))


def test_reporting_logs_do_not_include_secret_payload_or_raw_response(caplog):
    payload, _ = _cases()[0]
    private_marker = "response-body-private-marker"

    def handler(_request):
        return httpx.Response(200, text=private_marker)

    with caplog.at_level(logging.INFO):
        with pytest.raises(AgentServiceResponseError):
            asyncio.run(_call(_client(handler), payload))

    rendered = caplog.text
    assert SECRET not in rendered
    assert private_marker not in rendered
    assert "attempt_counts_by_status" not in rendered
    assert "Not Started" not in rendered
