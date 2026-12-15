"""Restricted Technical Team operational routes (Issue #250).

Only service health and bounded, non-sensitive operational diagnostics are
exposed. Every route requires a server-side authenticated Technical Team
identity. There are no routes here for candidate data, exam content, answer
keys, recordings, HR reports, exports, HR decisions, or account/role management.

Both routes report the same live probe results. ``/health`` is the health
contract; ``/diagnostics`` keeps its existing path and ``diagnostics_scope``
marker and adds the same probe detail. They are kept separate only because the
route already existed; no third surface is introduced.
"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import Engine

from app.api.dependencies.agent_client import AGENT_SERVICE_CLIENT_STATE_KEY
from app.api.dependencies.technical_auth import get_authenticated_technical
from app.core.config import load_health_check_timeout_seconds
from app.database.connection import engine
from app.integrations.agents.agent_client import AgentServiceClient
from app.schemas.technical import (
    TechnicalDiagnosticsResponse,
    TechnicalHealthResponse,
)
from app.services.technical_health import HealthSnapshot, collect_health

# The router-level dependency protects every route here, including routes added
# later, so a future handler cannot accidentally become public.
router = APIRouter(
    prefix="/api/v1/technical", tags=["technical"],
    dependencies=[Depends(get_authenticated_technical)],
)


def get_health_engine() -> Engine:
    """Return the SQLAlchemy engine the PostgreSQL probe runs against.

    This is a dependency so tests can substitute a failing or slow engine
    without touching the application-wide engine.
    """

    return engine


async def _snapshot(request: Request, health_engine: Engine) -> HealthSnapshot:
    """Run the live probes using the Backend's own engine and Agent client.

    The Agent client is read from application state rather than injected as a
    required dependency: a missing client is a wiring defect, and the health
    route reports it as an unhealthy Agent check instead of failing the request.
    """

    agent_client = getattr(request.app.state, AGENT_SERVICE_CLIENT_STATE_KEY, None)
    if not isinstance(agent_client, AgentServiceClient):
        agent_client = None
    return await collect_health(
        health_engine,
        agent_client,
        load_health_check_timeout_seconds(),
    )


@router.get("/health", response_model=TechnicalHealthResponse)
async def technical_health(
    request: Request,
    health_engine: Engine = Depends(get_health_engine),
) -> TechnicalHealthResponse:
    """Return live service health status for an authenticated Technical account."""

    snapshot = await _snapshot(request, health_engine)
    return TechnicalHealthResponse(
        status=snapshot.status,
        service="backend",
        checked_at=snapshot.checked_at,
        duration_ms=snapshot.duration_ms,
        services=snapshot.services,
    )


@router.get("/diagnostics", response_model=TechnicalDiagnosticsResponse)
async def technical_diagnostics(
    request: Request,
    health_engine: Engine = Depends(get_health_engine),
) -> TechnicalDiagnosticsResponse:
    """Return only fixed, non-sensitive operational status fields."""

    snapshot = await _snapshot(request, health_engine)
    return TechnicalDiagnosticsResponse(
        service="backend",
        status=snapshot.status,
        diagnostics_scope="operational",
        checked_at=snapshot.checked_at,
        duration_ms=snapshot.duration_ms,
        services=snapshot.services,
    )
