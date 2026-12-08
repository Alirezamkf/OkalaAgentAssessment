"""AI-FR-04 explanation workflow for Backend-calculated HR report results."""

import logging
import time
from datetime import datetime, timezone

from app.core.correlation import correlation_id_fingerprint
from app.core.errors import AgentServiceError
from app.integrations.llm.protocol import LLMProvider
from app.prompts.hr_reporting import build_hr_reporting_prompt
from app.schemas.hr_reporting import (
    EMPTY_REPORT_EXPLANATION,
    NaturalLanguageReportingInput,
    NaturalLanguageReportingOutput,
    ReportResultState,
    ReportingCategory,
)
from app.services.validation import (
    validate_hr_reporting_input,
    validate_hr_reporting_result,
)


logger = logging.getLogger(__name__)


def _empty_result(
    source: NaturalLanguageReportingInput,
) -> NaturalLanguageReportingOutput:
    report = source.root
    return NaturalLanguageReportingOutput(
        category=ReportingCategory(report.category),
        result_state=ReportResultState.EMPTY,
        explanation=EMPTY_REPORT_EXPLANATION,
    )


async def handle_hr_reporting(
    source: NaturalLanguageReportingInput,
    *,
    provider: LLMProvider,
    correlation_id: str,
) -> NaturalLanguageReportingOutput:
    """Explain supported Backend results without changing their calculations."""

    started_at = datetime.now(timezone.utc).isoformat()
    start_clock = time.perf_counter()
    log_context: dict[str, str] = {"operation": "hr_reporting"}
    fingerprint = correlation_id_fingerprint(correlation_id)
    if fingerprint is not None:
        log_context["correlation_fingerprint"] = fingerprint
    logger.info(
        "Agent workflow started",
        extra={**log_context, "started_at": started_at},
    )

    try:
        validated_source = validate_hr_reporting_input(source)
        if validated_source.root.result.state == "empty":
            output = _empty_result(validated_source)
        else:
            result = await provider.generate(
                build_hr_reporting_prompt(validated_source),
                response_model=NaturalLanguageReportingOutput,
                correlation_id=correlation_id,
            )
            output = validate_hr_reporting_result(result.output, validated_source)
    except Exception as exc:
        failure_category = (
            exc.code if isinstance(exc, AgentServiceError) else "workflow_error"
        )
        logger.warning(
            "Agent workflow completed",
            extra={
                **log_context,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "duration_ms": (time.perf_counter() - start_clock) * 1000,
                "outcome": "failure",
                "failure_category": failure_category,
            },
        )
        raise

    logger.info(
        "Agent workflow completed",
        extra={
            **log_context,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": (time.perf_counter() - start_clock) * 1000,
            "outcome": "success",
            "workflow_status": output.result_state.value,
        },
    )
    return output
