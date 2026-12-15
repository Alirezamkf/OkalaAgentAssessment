"""Stateless assistant chat workflow using the configured LLM provider."""

import logging
import time
from datetime import datetime, timezone

from app.core.correlation import correlation_id_fingerprint
from app.core.errors import AgentServiceError
from app.integrations.llm.protocol import LLMProvider
from app.prompts.assistant_chat import build_assistant_chat_prompt
from app.schemas.assistant_chat import AssistantChatInput, AssistantChatOutput


logger = logging.getLogger(__name__)


async def handle_assistant_chat(
    source: AssistantChatInput,
    *,
    provider: LLMProvider,
    correlation_id: str,
) -> AssistantChatOutput:
    started_at = datetime.now(timezone.utc).isoformat()
    start_clock = time.perf_counter()
    log_context: dict[str, str] = {"operation": "assistant_chat"}
    fingerprint = correlation_id_fingerprint(correlation_id)
    if fingerprint is not None:
        log_context["correlation_fingerprint"] = fingerprint
    logger.info("Agent workflow started", extra={**log_context, "started_at": started_at})
    try:
        result = await provider.generate(
            build_assistant_chat_prompt(source),
            response_model=AssistantChatOutput,
            correlation_id=correlation_id,
        )
        output = AssistantChatOutput.model_validate(result.output)
    except Exception as exc:
        failure_category = exc.code if isinstance(exc, AgentServiceError) else "workflow_error"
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
        },
    )
    return output
