"""Focused AI-FR-04 orchestration tests (Issue #54)."""

import asyncio
import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.reporting_category import ReportingCategory
from app.services import hr_reporting_orchestration as workflow
from app.services.hr_query_classifier import (
    ClassificationOutcome,
    ClassificationResult,
)
from app.services.hr_reporting_orchestration import (
    AMBIGUOUS_QUERY_MESSAGE,
    UNSUPPORTED_QUERY_MESSAGE,
    HRReportingParameterError,
    orchestrate_hr_reporting,
)


class FakeClient:
    def __init__(self, explanation="گزارش بر اساس داده‌های ثبت‌شده آماده شد."):
        self.calls = []
        self.explanation = explanation

    async def explain_hr_report(self, payload):
        self.calls.append(payload.model_dump(mode="json"))
        return SimpleNamespace(explanation=self.explanation)


def test_unsupported_query_never_calls_calculator_or_agent(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(
            ClassificationOutcome.UNSUPPORTED,
            message=UNSUPPORTED_QUERY_MESSAGE,
        ),
    )
    def fail(*args, **kwargs):
        raise AssertionError("unsupported query must not dispatch")
    monkeypatch.setattr(workflow, "dispatch_hr_report", fail)
    client = FakeClient()

    result = asyncio.run(orchestrate_hr_reporting(object(), "پرسش خارج از دامنه", client=client))

    assert result.explanation == UNSUPPORTED_QUERY_MESSAGE
    assert client.calls == []


def test_ambiguous_query_never_calls_calculator_or_agent(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(ClassificationOutcome.AMBIGUOUS),
    )
    client = FakeClient()
    result = asyncio.run(orchestrate_hr_reporting(object(), "درخواست مبهم", client=client))
    assert result.explanation == AMBIGUOUS_QUERY_MESSAGE
    assert client.calls == []


def test_score_statistics_requires_exam_reference_before_database_or_agent(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(
            ClassificationOutcome.SUPPORTED,
            ReportingCategory.EXAM_SCORE_STATISTICS,
        ),
    )
    def fail(*args, **kwargs):
        raise AssertionError("calculator must not run without exam reference")
    monkeypatch.setattr(workflow, "dispatch_hr_report", fail)
    client = FakeClient()

    try:
        asyncio.run(orchestrate_hr_reporting(object(), "میانگین نمره آزمون", client=client))
    except HRReportingParameterError:
        pass
    else:
        raise AssertionError("missing exam reference must fail")
    assert client.calls == []


def test_supported_query_dispatches_once_and_agent_receives_only_category_and_result(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(
            ClassificationOutcome.SUPPORTED,
            ReportingCategory.ATTEMPT_COUNTS_BY_STATUS,
        ),
    )
    calls = []
    def dispatch(db, category, *, exam_id=None):
        calls.append((category, exam_id))
        return workflow.DispatchedReport(
            category=category,
            result={"state": "available", "data": {
                "status_counts": [
                    {"status": "Not Started", "count": 1},
                    {"status": "In Progress", "count": 0},
                    {"status": "Submitted", "count": 0},
                    {"status": "Timed Out", "count": 0},
                    {"status": "Interrupted", "count": 0},
                    {"status": "Cancelled", "count": 0},
                ]
            }},
        )
    monkeypatch.setattr(workflow, "dispatch_hr_report", dispatch)
    client = FakeClient()

    result = asyncio.run(orchestrate_hr_reporting(
        object(), "متن محرمانه پرسش HR", client=client
    ))

    assert len(calls) == 1
    assert calls[0] == (ReportingCategory.ATTEMPT_COUNTS_BY_STATUS, None)
    assert len(client.calls) == 1
    assert set(client.calls[0]) == {"category", "result"}
    assert "متن محرمانه پرسش HR" not in repr(client.calls)
    assert result.explanation == client.explanation
    assert result.result["data"]["status_counts"][0]["count"] == 1


def test_agent_failure_returns_controlled_error_without_replacing_backend_result(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(
            ClassificationOutcome.SUPPORTED,
            ReportingCategory.ATTEMPT_COUNTS_BY_STATUS,
        ),
    )
    payload = {
        "state": "available",
        "data": {
            "status_counts": [
                {"status": status, "count": 0}
                for status in (
                    "Not Started", "In Progress", "Submitted",
                    "Timed Out", "Interrupted", "Cancelled",
                )
            ]
        },
    }
    monkeypatch.setattr(
        workflow,
        "dispatch_hr_report",
        lambda *args, **kwargs: workflow.DispatchedReport(
            ReportingCategory.ATTEMPT_COUNTS_BY_STATUS, payload
        ),
    )

    class BrokenClient:
        async def explain_hr_report(self, _payload):
            raise RuntimeError("provider details must not escape")

    from app.services.hr_reporting_orchestration import HRReportingAgentError
    try:
        asyncio.run(
            orchestrate_hr_reporting(
                object(), "تعداد تلاش‌ها به تفکیک وضعیت", client=BrokenClient()
            )
        )
    except HRReportingAgentError as exc:
        assert str(exc) == "A Persian explanation is currently unavailable"
    else:
        raise AssertionError("Agent failure must be controlled")


def test_calculation_failure_is_controlled_and_agent_is_not_called(monkeypatch):
    monkeypatch.setattr(
        workflow,
        "classify_hr_query",
        lambda query: ClassificationResult(
            ClassificationOutcome.SUPPORTED,
            ReportingCategory.ATTEMPT_COUNTS_BY_STATUS,
        ),
    )
    monkeypatch.setattr(
        workflow,
        "dispatch_hr_report",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("database detail")),
    )
    client = FakeClient()

    from app.services.hr_reporting_orchestration import HRReportingCalculationError
    try:
        asyncio.run(
            orchestrate_hr_reporting(
                object(), "تعداد تلاش‌ها به تفکیک وضعیت", client=client
            )
        )
    except HRReportingCalculationError as exc:
        assert str(exc) == "The requested report could not be calculated"
    else:
        raise AssertionError("calculation failure must be controlled")
    assert client.calls == []
