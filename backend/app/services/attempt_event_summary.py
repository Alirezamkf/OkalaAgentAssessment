"""Backend orchestration for the AI-FR-01 Attempt Event Summary workflow.

Scope
-----
This module coordinates two existing pieces and adds no third:

1. ``load_attempt_event_summary_request`` (Issue #35) reads one attempt's
   approved event facts from PostgreSQL.
2. ``AgentServiceClient.summarize_attempt_events`` (Issue #29) sends those facts
   to the Agent Service and returns the validated Issue #32 response.

It retrieves, delegates, and returns. It does not authorize, does not check
attempt existence, does not build prompts, does not call an LLM directly, and
persists nothing.

Authorization boundary
----------------------
The caller MUST authorize access before invoking this service. The API layer
authenticates the HR admin and confirms the requested attempt is one that admin
may read. This service neither enforces nor independently verifies
authorization: it trusts the ``attempt_id`` it is handed and passes it unchanged
to the provider, which filters by that single value.

A *nonexistent* attempt ID produces the empty outcome, because the provider
returns no events for it. An attempt ID the caller was not authorized to read is
not detected here, which is precisely why authorization must happen first.

Empty outcome
-------------
An attempt with no recorded events is answered locally and deterministically:
``status=empty`` with the approved Persian message and no events. The Agent
Service is not contacted, so the no-events answer is available even when the
Agent Service is down or unconfigured. AI-FR-01 requires that a no-event attempt
says no event was recorded; it does not require a model to say it.

Insufficient-data threshold
---------------------------
The ``fewer than two events`` rule belongs to the Agent Service workflow
(Issue #34), which returns ``status=insufficient_data`` with a null summary and
the original events, without invoking the LLM. This service deliberately does
not restate that threshold: a one-event attempt is delegated like any other
non-empty attempt, so the rule has exactly one owner and cannot drift. The
Backend does not need to know the number.

Failure isolation (AI-FR-03)
----------------------------
The existing typed errors from the Agent client and the provider propagate
unchanged. Nothing is caught, wrapped, or converted into a summary, because a
fabricated summary is worse than an honest failure.

Raw events stay available independently of AI availability: the provider call
and the Agent call are sequential and the Agent call never touches the database,
so a failure in the second cannot affect the first. This service performs no
``add``, ``commit``, or ``flush``, and never mutates or deletes event rows. After
any Agent failure the same events remain retrievable through
``load_attempt_event_summary_request``.

Client lifecycle
----------------
The ``AgentServiceClient`` is injected as a required keyword argument and is
owned by the caller. This service never constructs, caches, or closes it: the
client holds a pooled ``httpx.AsyncClient`` whose lifecycle belongs to the
application lifespan, not to a single orchestration call.
"""

from sqlalchemy.orm import Session

from app.integrations.agents.agent_client import AgentServiceClient
from app.integrations.agents.contracts import (
    EMPTY_EVENT_SUMMARY,
    AttemptEventSummaryResponse,
    AttemptEventSummaryStatus,
)
from app.services.attempt_event_provider import load_attempt_event_summary_request

__all__ = ["summarize_attempt_events"]


def _empty_summary_response() -> AttemptEventSummaryResponse:
    """Build the approved no-events outcome without contacting the Agent.

    Constructed through the contract itself, so the empty shape is validated by
    the same model the Agent response is validated by.
    """

    return AttemptEventSummaryResponse(
        status=AttemptEventSummaryStatus.EMPTY,
        summary=EMPTY_EVENT_SUMMARY,
        events=[],
    )


async def summarize_attempt_events(
    db: Session,
    attempt_id: int,
    *,
    client: AgentServiceClient,
) -> AttemptEventSummaryResponse:
    """Return the AI-FR-01 summary outcome for one authorized attempt.

    The caller must already have authorized ``attempt_id``. An attempt with no
    events returns the approved empty outcome locally; any other attempt is
    delegated to the Agent Service through the injected client, and its
    validated response is returned unchanged.

    Provider and Agent client errors propagate as their existing typed
    exceptions. No summary is fabricated, and no event data is modified.
    """

    request = load_attempt_event_summary_request(db, attempt_id)

    if not request.events:
        return _empty_summary_response()

    return await client.summarize_attempt_events(request)
