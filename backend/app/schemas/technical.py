"""Strict response contracts for Technical Team operational routes (Issue #250).

These models contain only fixed, non-sensitive operational fields. They cannot
carry candidate data, exam content, answer keys, recordings, HR reports, HR
decisions, or free-form log text, so an endpoint using them cannot leak those
categories even if its implementation changes later.

Health states
-------------
``healthy``   the live probe succeeded within the configured latency bound.
``degraded``  the probe succeeded but slowly, or a non-fatal configuration gap
              exists (for example the Agent Service answers but the Backend
              holds no credential to call its protected workflows).
``unhealthy`` the probe failed, timed out, or returned an unusable answer.

``detail`` is a fixed code, never a message copied from an exception, a
connection string, a host name, or a stack trace.
"""

from datetime import datetime
from typing import Literal

from app.schemas.base import StrictModel


ServiceStatus = Literal["healthy", "degraded", "unhealthy"]

HealthDetail = Literal[
    "database_unavailable",
    "database_timeout",
    "database_slow",
    "agent_not_configured",
    "agent_unavailable",
    "agent_timeout",
    "agent_slow",
    "agent_unexpected_status",
    "agent_invalid_response",
    "agent_not_healthy",
    "agent_auth_not_configured",
    "dependency_degraded",
    "dependency_unavailable",
]


class ServiceHealth(StrictModel):
    """Result of one live probe against a Backend dependency."""

    status: ServiceStatus
    latency_ms: float | None = None
    detail: HealthDetail | None = None


class TechnicalServiceHealth(StrictModel):
    """The four checks the Technical surface reports, named explicitly."""

    backend: ServiceHealth
    postgresql: ServiceHealth
    agent_service: ServiceHealth
    agent_connection: ServiceHealth


class TechnicalHealthResponse(StrictModel):
    """Live service health status safe for Technical Team consumption."""

    status: ServiceStatus
    service: Literal["backend"]
    checked_at: datetime
    duration_ms: float
    services: TechnicalServiceHealth


class TechnicalDiagnosticsResponse(StrictModel):
    """Bounded, non-sensitive operational diagnostics.

    It carries the same live probe results as the health route plus the fixed
    ``diagnostics_scope`` marker the route has always returned. There are no
    free-form strings, no database identifiers, no counts of candidate or exam
    records, and no log content, so no sensitive information can be returned
    through this contract.
    """

    service: Literal["backend"]
    status: ServiceStatus
    diagnostics_scope: Literal["operational"]
    checked_at: datetime
    duration_ms: float
    services: TechnicalServiceHealth
