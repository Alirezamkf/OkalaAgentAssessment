import asyncio
import logging
from typing import Any, TypeVar

import pytest
from pydantic import BaseModel

from app.core.errors import AgentServiceError
from app.integrations.llm.errors import (
    LLMProviderConnectionError,
    LLMProviderHTTPError,
    LLMProviderResponseError,
    LLMProviderTimeoutError,
)
from app.integrations.llm.protocol import LLMResult
from app.schemas.hr_reporting import (
    EMPTY_REPORT_EXPLANATION,
    NaturalLanguageReportingInput,
    NaturalLanguageReportingOutput,
)
from app.services.workflows.hr_reporting import handle_hr_reporting


OutputT = TypeVar("OutputT", bound=BaseModel)


def report_payload(category: str, *, empty: bool = False) -> dict[str, object]:
    if empty:
        result: dict[str, object] = {"state": "empty"}
        if category == "exam_score_statistics":
            result["eligible_finalized_score_count"] = 0
        return {"category": category, "result": result}

    data_by_category: dict[str, dict[str, object]] = {
        "attempt_counts_by_status": {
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
        "exam_score_statistics": {
            "eligible_finalized_score_count": 4,
            "average_score": 12.5,
            "minimum_score": 10,
            "maximum_score": 15,
        },
        "attempts_with_highest_event_count": {
            "maximum_recorded_event_count": 7,
            "tied_attempt_count": 2,
        },
        "recording_completeness": {
            "recording_counts": [
                {"status": status, "count": count}
                for status, count in (
                    ("Complete", 3),
                    ("No Recording", 0),
                    ("Incomplete", 2),
                )
            ]
        },
    }
    return {
        "category": category,
        "result": {"state": "available", "data": data_by_category[category]},
    }


def expected_output(category: str) -> dict[str, str]:
    explanations = {
        "attempt_counts_by_status": (
            "وضعیت‌ها: Not Started 0، In Progress 1، Submitted 2، Timed Out 3، "
            "Interrupted 4، Cancelled 5."
        ),
        "exam_score_statistics": "گزارش: 4، 12.5، 10، 15.",
        "attempts_with_highest_event_count": "بیشترین رخداد 7 و تعداد تلاش‌های برابر 2 است.",
        "recording_completeness": (
            "وضعیت ضبط: Complete 3، No Recording 0، Incomplete 2."
        ),
    }
    return {
        "category": category,
        "result_state": "available",
        "explanation": explanations[category],
    }


class FakeProvider:
    def __init__(self, output: Any = None, error: Exception | None = None) -> None:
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


@pytest.mark.parametrize(
    "category",
    [
        "attempt_counts_by_status",
        "exam_score_statistics",
        "attempts_with_highest_event_count",
        "recording_completeness",
    ],
)
def test_supported_category_uses_backend_result_and_validates_explanation(
    category: str,
) -> None:
    source = NaturalLanguageReportingInput.model_validate(report_payload(category))
    original_data = source.model_dump(mode="python")
    provider = FakeProvider(expected_output(category))
    correlation_id = "hr-report-workflow-correlation"

    result = asyncio.run(
        handle_hr_reporting(
            source,
            provider=provider,
            correlation_id=correlation_id,
        )
    )

    assert isinstance(result, NaturalLanguageReportingOutput)
    assert result.model_dump(mode="json") == expected_output(category)
    assert len(provider.calls) == 1
    assert provider.calls[0]["response_model"] is NaturalLanguageReportingOutput
    assert provider.calls[0]["correlation_id"] == correlation_id
    assert source.model_dump(mode="python") == original_data
    prompt = str(provider.calls[0]["prompt"])
    assert "private-original-query-sentinel" not in prompt
    assert '"category":"' + category + '"' in prompt


@pytest.mark.parametrize(
    "category",
    [
        "attempt_counts_by_status",
        "exam_score_statistics",
        "attempts_with_highest_event_count",
        "recording_completeness",
    ],
)
def test_empty_result_returns_approved_no_data_message_without_provider_call(
    category: str,
) -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload(category, empty=True)
    )
    provider = FakeProvider()

    result = asyncio.run(
        handle_hr_reporting(
            source,
            provider=provider,
            correlation_id="empty-hr-report-correlation",
        )
    )

    assert result.category.value == category
    assert result.result_state.value == "empty"
    assert result.explanation == EMPTY_REPORT_EXPLANATION
    assert provider.calls == []


@pytest.mark.parametrize(
    "provider_error",
    [
        LLMProviderConnectionError("private-provider-detail-sentinel"),
        LLMProviderTimeoutError("private-provider-detail-sentinel"),
        LLMProviderHTTPError(429),
        LLMProviderResponseError(),
    ],
)
def test_provider_failures_propagate_without_fabricated_explanation(
    provider_error: Exception,
) -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload("exam_score_statistics")
    )
    provider = FakeProvider(error=provider_error)

    with pytest.raises(type(provider_error)) as raised:
        asyncio.run(
            handle_hr_reporting(
                source,
                provider=provider,
                correlation_id="failed-hr-report-correlation",
            )
        )

    assert raised.value is provider_error
    assert len(provider.calls) == 1


def test_malformed_or_changed_numeric_output_is_rejected() -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload("exam_score_statistics")
    )
    provider = FakeProvider(
        {
            **expected_output("exam_score_statistics"),
            "explanation": "گزارش: 4، 12.4، 10، 15 و 99.",
        }
    )

    with pytest.raises(AgentServiceError) as raised:
        asyncio.run(
            handle_hr_reporting(
                source,
                provider=provider,
                correlation_id="malformed-hr-report-correlation",
            )
        )

    assert raised.value.code == "workflow_output_invalid"
    assert "99" not in str(raised.value)


def test_failure_logs_only_safe_category_and_not_private_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload("exam_score_statistics")
    )
    private_detail = "private-provider-detail-sentinel"
    provider = FakeProvider(error=LLMProviderTimeoutError(private_detail))

    with caplog.at_level(logging.INFO):
        with pytest.raises(LLMProviderTimeoutError):
            asyncio.run(
                handle_hr_reporting(
                    source,
                    provider=provider,
                    correlation_id="private-hr-report-correlation",
                )
            )

    assert private_detail not in caplog.text
    assert "Backend-calculated input" not in caplog.text
    completed = next(
        record
        for record in caplog.records
        if record.getMessage() == "Agent workflow completed"
    )
    assert completed.operation == "hr_reporting"
    assert completed.outcome == "failure"
    assert completed.failure_category == "provider_timeout"
