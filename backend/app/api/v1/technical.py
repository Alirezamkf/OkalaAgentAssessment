"""Restricted Technical Team operational routes (Issue #250).

Only service health and bounded, non-sensitive operational diagnostics are
exposed. Every route requires a server-side authenticated Technical Team
identity. There are no routes here for candidate data, exam content, answer
keys, recordings, HR reports, exports, HR decisions, or account/role management.
"""

from fastapi import APIRouter, Depends

from app.api.dependencies.technical_auth import get_authenticated_technical
from app.schemas.technical import (
    TechnicalDiagnosticsResponse,
    TechnicalHealthResponse,
)

# The router-level dependency protects every route here, including routes added
# later, so a future handler cannot accidentally become public.
router = APIRouter(
    prefix="/api/v1/technical", tags=["technical"],
    dependencies=[Depends(get_authenticated_technical)],
)


@router.get("/health", response_model=TechnicalHealthResponse)
def technical_health() -> TechnicalHealthResponse:
    """Return service health status for an authenticated Technical account."""

    return TechnicalHealthResponse(status="healthy", service="backend")


@router.get("/diagnostics", response_model=TechnicalDiagnosticsResponse)
def technical_diagnostics() -> TechnicalDiagnosticsResponse:
    """Return only fixed, non-sensitive operational status fields."""

    return TechnicalDiagnosticsResponse(
        service="backend", status="healthy", diagnostics_scope="operational"
    )
