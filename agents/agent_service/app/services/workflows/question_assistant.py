"""Question assistant chat workflow using the configured LLM provider.

Stateless by design: the conversation arrives with the request and is never
stored. The whole conversation is serialized into one prompt (see
``app.prompts.question_assistant``), so the shared provider adapter is reused
without modification.
"""

import logging
import time
from datetime import datetime, timezone

from app.core.correlation import correlation_id_fingerprint
from app.core.errors import AgentServiceError
from app.integrations.llm.protocol import LLMProvider
from app.prompts.question_assistant import build_question_assistant_prompt
from app.schemas.question_assistant import QuestionAssistantInput, QuestionAssistantOutput


logger = logging.getLogger(__name__)


async def handle_question_assistant_chat(
    source: QuestionAssistantInput,
    *,
    provider: LLMProvider,
    correlation_id: str,
) -> QuestionAssistantOutput:
    started_at = datetime.now(timezone.utc).isoformat()
    start_clock = time.perf_counter()
    log_context: dict[str, str] = {"operation": "question_assistant"}
    fingerprint = correlation_id_fingerprint(correlation_id)
    if fingerprint is not None:
        log_context["correlation_fingerprint"] = fingerprint
    logger.info("Agent workflow started", extra={**log_context, "started_at": started_at})
    try:
        result = await provider.generate(
            build_question_assistant_prompt(source),
            response_model=QuestionAssistantOutput,
            correlation_id=correlation_id,
        )
        output = QuestionAssistantOutput.model_validate(result.output)
    except Exception as exc:
        failure_category = exc.code if isinstance(exc, AgentServiceError) else "workflow_error"
        logger.warning(
            "Agent workflow completed",
            extra={
                **log_context,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "duration_ms": round((time.perf_counter() - start_clock) * 1000, 3),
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
            "duration_ms": round((time.perf_counter() - start_clock) * 1000, 3),
            "outcome": "success",
        },
    )
    return output