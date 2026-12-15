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


OperationalSeverity = Literal["info", "warning", "error"]

OperationalService = Literal["backend", "postgresql", "agent_service"]

OperationalCategory = Literal[
    "application_error",
    "database_error",
    "agent_service_error",
    "authentication_failure",
    "authorization_failure",
    "availability_transition",
]


class OperationalEventModel(StrictModel):
    """One recorded operational event, safe for Technical Support.

    Every field is a fixed code, a bounded message chosen by the call site, or
    a scalar. There is no free-form log text, no request body, no header, no
    stack trace, and no identifier of a candidate, exam, or HR record.
    """

    event_id: str
    timestamp: datetime
    severity: OperationalSeverity
    service: OperationalService
    category: OperationalCategory
    message: str
    correlation_fingerprint: str | None = None
    http_status: int | None = None
    error_type: str | None = None


class OperationalEventsPage(StrictModel):
    """One page of operational events, newest first."""

    events: list[OperationalEventModel]
    total: int
    limit: int
    offset: int


class TechnicalDiagnosticsResponse(StrictModel):
    """Bounded, non-sensitive operational diagnostics.

    It carries the same live probe results as the health route, the fixed
    ``diagnostics_scope`` marker the route has always returned, and one page of
    recent operational events. There are no free-form strings, no database
    identifiers, no counts of candidate or exam records, and no log content, so
    no sensitive information can be returned through this contract.
    """

    service: Literal["backend"]
    status: ServiceStatus
    diagnostics_scope: Literal["operational"]
    checked_at: datetime
    duration_ms: float
    services: TechnicalServiceHealth
    events: OperationalEventsPage
