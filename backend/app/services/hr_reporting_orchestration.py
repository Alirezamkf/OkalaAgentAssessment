"""Application orchestration for AI-FR-04 HR natural-language reporting (Issue #54).

Classification, parameter validation, deterministic calculations and result
selection remain in Backend. The Agent receives only the approved category and
the structured result; the original Persian query is never forwarded.
"""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.domain.reporting_category import ReportingCategory
from app.integrations.agents.agent_client import AgentServiceClient
from app.integrations.agents.hr_reporting_contracts import (
    NaturalLanguageReportingInput,
    NaturalLanguageReportingOutput,
)
from app.services.hr_query_classifier import (
    ClassificationOutcome,
    classify_hr_query,
)
from app.services.hr_reporting_dispatcher import (
    DispatchedReport,
    ReportingDispatchError,
    dispatch_hr_report,
)


UNSUPPORTED_QUERY_MESSAGE = "خارج از گزارش‌های پشتیبانی‌شده"
AMBIGUOUS_QUERY_MESSAGE = "درخواست گزارش مبهم است؛ لطفاً فقط یکی از گزارش‌های پشتیبانی‌شده را مشخص کنید."


class HRReportingOrchestrationError(RuntimeError):
    """Base class for controlled HR reporting workflow failures."""


class HRReportingParameterError(HRReportingOrchestrationError):
    """A supported report is missing a required parameter."""


class HRReportingCalculationError(HRReportingOrchestrationError):
    """A deterministic Backend calculator failed."""


class HRReportingAgentError(HRReportingOrchestrationError):
    """The Agent could not provide a validated explanation."""


@dataclass(frozen=True)
class HRReportingOutcome:
    """Validated explanation plus the authoritative Backend result."""

    category: ReportingCategory | None
    result: dict[str, Any] | None
    explanation: str
    related_attempt_ids: tuple[int, ...] = ()


def _category_requires_exam(category: ReportingCategory) -> bool:
    return category is ReportingCategory.EXAM_SCORE_STATISTICS


async def orchestrate_hr_reporting(
    db: Session,
    query: str,
    *,
    client: AgentServiceClient,
    exam_id: int | None = None,
) -> HRReportingOutcome:
    """Run classification → one calculator → bounded Agent explanation."""
    classification = classify_hr_query(query)
    if classification.outcome is ClassificationOutcome.UNSUPPORTED:
        return HRReportingOutcome(None, None, UNSUPPORTED_QUERY_MESSAGE)
    if classification.outcome is ClassificationOutcome.AMBIGUOUS:
        return HRReportingOutcome(None, None, AMBIGUOUS_QUERY_MESSAGE)

    category = classification.category
    if category is None:
        raise HRReportingOrchestrationError("Classification did not produce a category")

    if _category_requires_exam(category) and (
        isinstance(exam_id, bool) or not isinstance(exam_id, int) or exam_id <= 0
    ):
        raise HRReportingParameterError("An exam reference is required for score statistics")

    try:
        dispatched: DispatchedReport = dispatch_hr_report(
            db,
            category,
            exam_id=exam_id,
        )
    except ReportingDispatchError as exc:
        raise HRReportingParameterError(str(exc)) from None
    except Exception:
        # Never expose SQL, stored values, or internal exception details.
        raise HRReportingCalculationError("The requested report could not be calculated") from None

    try:
        request = NaturalLanguageReportingInput.model_validate(
            {"category": category.value, "result": dispatched.result}
        )
        explanation: NaturalLanguageReportingOutput = await client.explain_hr_report(request)
    except Exception:
        raise HRReportingAgentError("A Persian explanation is currently unavailable") from None

    # Keep the original Backend result and IDs separate from the Agent output.
    # The Agent response is validated against the request by the client and can
    # never replace or mutate these deterministic values.
    return HRReportingOutcome(
        category=category,
        result=dispatched.result,
        explanation=explanation.explanation,
        related_attempt_ids=dispatched.related_attempt_ids,
    )
