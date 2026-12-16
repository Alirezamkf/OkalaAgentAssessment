"""Dedicated Backend-to-Agent-Service client for the HR question assistant.

Feature-specific conversation validation, wire payload, and response contract
live here. Transport, shared-secret authentication, correlation IDs, timeouts,
and safe error mapping are reused from the shared ``AgentServiceClient``: this
module only calls its ``post_workflow`` boundary and never re-implements it.
"""

import logging
import time
from datetime import datetime, timezone

from app.core.correlation import (
    correlation_id_fingerprint,
    get_current_correlation_id,
    is_valid_correlation_id,
    new_correlation_id,
)
from app.integrations.agents.question_assistant_registry import (
    QUESTION_ASSISTANT_CHAT_PATH,
)
from app.integrations.agents.agent_client import (
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
    _record_agent_service_failure,
)


logger = logging.getLogger(__name__)

# Conversation limits mirrored by the Backend request schema.
QUESTION_ASSISTANT_MAX_MESSAGES = 24
QUESTION_ASSISTANT_MAX_MESSAGE_LENGTH = 8000
QUESTION_ASSISTANT_MAX_TOTAL_LENGTH = 24000
QUESTION_ASSISTANT_MAX_ANSWER_LENGTH = 16000


def _validate_conversation(conversation: object) -> list[dict[str, str]]:
    """Reject any conversation that is not an ordered user/assistant history.

    The endpoint schema validates the same shape; this guard keeps the client
    safe when called directly. Only ``user`` and ``assistant`` roles are
    accepted, and the latest message must come from the user.
    """

    if not isinstance(conversation, list) or not 1 <= len(conversation) <= QUESTION_ASSISTANT_MAX_MESSAGES:
        raise ValueError("Question assistant conversation is invalid")
    total_length = 0
    for item in conversation:
        if not isinstance(item, dict) or set(item) != {"role", "content"}:
            raise ValueError("Question assistant conversation is invalid")
        role, content = item["role"], item["content"]
        if role not in {"user", "assistant"} or not isinstance(content, str):
            raise ValueError("Question assistant conversation is invalid")
        if not content.strip() or len(content) > QUESTION_ASSISTANT_MAX_MESSAGE_LENGTH:
            raise ValueError("Question assistant conversation is invalid")
        total_length += len(content)
    if total_length > QUESTION_ASSISTANT_MAX_TOTAL_LENGTH or conversation[-1]["role"] != "user":
        raise ValueError("Question assistant conversation is invalid")
    return conversation


def _validate_answer(body: object) -> str:
    """Accept only the exact ``{"answer": "..."}`` contract from the Agent."""

    if (
        not isinstance(body, dict)
        or set(body) != {"answer"}
        or not isinstance(body["answer"], str)
        or not body["answer"].strip()
        or len(body["answer"]) > QUESTION_ASSISTANT_MAX_ANSWER_LENGTH
    ):
        raise ValueError("Agent Service response failed contract validation")
    return body["answer"]


async def chat_question_assistant(
    client: AgentServiceClient,
    conversation: list[dict[str, str]],
) -> str:
    """Forward one question-assistant conversation and validate its answer.

    The conversation is a list of ``{"role": "user"|"assistant",
    "content": ...}`` dictionaries in chronological order, supplied by the
    caller and never stored. Errors stay safe: no payload, credential, or
    provider detail is logged or returned.
    """

    _validate_conversation(conversation)
    correlation_id = get_current_correlation_id()
    if not is_valid_correlation_id(correlation_id):
        correlation_id = new_correlation_id()
    started_at = datetime.now(timezone.utc).isoformat()
    start_clock = time.perf_counter()
    log_context = {
        "operation": "question_assistant",
        "correlation_fingerprint": correlation_id_fingerprint(correlation_id),
        "started_at": started_at,
    }
    logger.info("Backend Agent Service workflow started", extra=log_context)
    try:
        response = await client.post_workflow(
            QUESTION_ASSISTANT_CHAT_PATH,
            {"messages": conversation},
            correlation_id=correlation_id,
            _log_operation=False,
        )
        answer = _validate_answer(response.json())
    except Exception as exc:
        failure_category = (
            exc.code
            if isinstance(
                exc,
                (
                    AgentServiceAuthenticationNotConfiguredError,
                    AgentServiceUnavailableError,
                    AgentServiceTimeoutError,
                    AgentServiceResponseError,
                    AgentServiceHTTPError,
                ),
            )
            else "request_failed"
        )
        logger.warning(
            "Backend Agent Service workflow completed",
            extra={
                **log_context,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "duration_ms": (time.perf_counter() - start_clock) * 1000,
                "outcome": "failure",
                "failure_category": failure_category,
            },
        )
        _record_agent_service_failure(failure_category, http_status=getattr(exc, "http_status_code", None))
        if isinstance(exc, (ValueError, TypeError)):
            raise AgentServiceResponseError() from None
        raise
    logger.info(
        "Backend Agent Service workflow completed",
        extra={
            **log_context,
            "completed_at": datetime.now(timezone.utc).isoformat(),
            "duration_ms": (time.perf_counter() - start_clock) * 1000,
            "outcome": "success",
        },
    )
    return answer