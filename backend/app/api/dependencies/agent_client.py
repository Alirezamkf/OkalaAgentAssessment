"""Reusable Agent Service client dependency (Issue #37).

The Backend owns exactly one ``AgentServiceClient`` for the application's
lifetime. It is created by the application lifespan in ``app.main`` and closed
there on shutdown, so a request never constructs, caches, or closes a client of
its own. A per-request client would create and discard an ``httpx`` connection
pool on every call, which is the opposite of what the client was built for.
"""

from fastapi import Request

from app.integrations.agents.agent_client import AgentServiceClient

# The single state key the lifespan writes and this dependency reads.
AGENT_SERVICE_CLIENT_STATE_KEY = "agent_service_client"


def get_agent_service_client(request: Request) -> AgentServiceClient:
    """Return the application-owned Agent Service client.

    The lifespan always installs the client, so a missing one means the
    application was assembled without it. That is a wiring defect, not an Agent
    outage, and it must not be reported to a caller as one.
    """

    client = getattr(request.app.state, AGENT_SERVICE_CLIENT_STATE_KEY, None)
    if not isinstance(client, AgentServiceClient):
        raise RuntimeError("Agent Service client is not configured")
    return client
