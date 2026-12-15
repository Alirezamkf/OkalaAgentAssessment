"""Live health probes for the Technical Team operational routes (Issue #250).

Each dependency is probed for real, not inferred from process liveness:

* PostgreSQL: a ``SELECT 1`` executed on a fresh connection from the Backend's
  own SQLAlchemy engine. The connection is taken from the pool, so a broken
  pool, a refused connection, or a dead server all surface here.
* Agent Service: ``GET /health`` on the Agent Service, the same endpoint its
  Docker healthcheck uses. It is public by contract, so the probe needs no
  workflow credential and never invokes an LLM workflow.
* Backend-to-Agent connection: the Backend's ability to actually use the Agent
  Service, meaning the Agent Service answered the probe *and* the Backend holds
  a configured service credential. A missing credential is reported as
  ``degraded`` because the Agent Service is up but every protected workflow
  call would fail before leaving the Backend.

Status criteria
---------------
``healthy``   the probe succeeded and answered within the latency bound.
``degraded``  the probe succeeded but slowly, or a non-fatal configuration gap
              prevents protected calls (missing Agent Service credential).
``unhealthy`` the probe failed, timed out, or returned an unusable answer.

Every probe is bounded by ``HEALTH_CHECK_TIMEOUT_SECONDS`` so the health route
answers even when a dependency hangs. Failure details are fixed codes, never
exception text, host names, connection strings, or stack traces.
"""

import asyncio
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import Connection, Engine, text

from app.core.config import load_agent_service_shared_secret
from app.integrations.agents.agent_client import (
    AgentServiceClient,
    AgentServiceTimeoutError,
)
from app.schemas.technical import (
    HealthDetail,
    OperationalService,
    ServiceHealth,
    ServiceStatus,
    TechnicalServiceHealth,
)
from app.services.operational_events import record_operational_event

# Engineering defaults, not approved product requirements: the PRD specifies no
# latency bound for health. A probe that answers but exceeds these bounds is
# reported as degraded rather than healthy, because a slow dependency is not a
# healthy one. Change via the constants below.
DATABASE_DEGRADED_LATENCY_MS = 500.0
AGENT_DEGRADED_LATENCY_MS = 1000.0

AGENT_HEALTH_EXPECTED_SERVICE = "agent"
AGENT_HEALTH_EXPECTED_STATUS = "healthy"


@dataclass(frozen=True)
class ProbeOutcome:
    """Result of one probe, before it is shaped into the API contract."""

    status: ServiceStatus
    latency_ms: float | None = None
    detail: HealthDetail | None = None

    def as_service_health(self) -> ServiceHealth:
        return ServiceHealth(
            status=self.status,
            latency_ms=self.latency_ms,
            detail=self.detail,
        )


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


def _run_select_one(connection, timeout_seconds: float) -> None:
    """Execute ``SELECT 1`` on an open connection, bounded server-side if possible."""

    if connection.dialect.name == "postgresql":
        # Bound the statement server-side as well, so a stuck query is
        # cancelled by PostgreSQL rather than only abandoned by us.
        with connection.begin():
            connection.exec_driver_sql(
                f"SET LOCAL statement_timeout = {max(1, int(timeout_seconds * 1000))}"
            )
            connection.execute(text("SELECT 1"))
        return
    connection.execute(text("SELECT 1"))


def probe_database(bind: Engine | Connection, timeout_seconds: float) -> ProbeOutcome:
    """Run ``SELECT 1`` on a real connection from the Backend's engine.

    This is synchronous and is executed in a worker thread by
    ``check_database`` so a hung connection cannot block the event loop.
    """

    started = time.perf_counter()
    try:
        if isinstance(bind, Connection):
            _run_select_one(bind, timeout_seconds)
        else:
            with bind.connect() as connection:
                _run_select_one(connection, timeout_seconds)
    except Exception:
        # Any failure here means the database could not answer the probe. The
        # exception text is deliberately dropped: it can carry the host, port,
        # user, or connection string.
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=_elapsed_ms(started),
            detail="database_unavailable",
        )

    latency_ms = _elapsed_ms(started)
    if latency_ms > DATABASE_DEGRADED_LATENCY_MS:
        return ProbeOutcome(
            status="degraded", latency_ms=latency_ms, detail="database_slow"
        )
    return ProbeOutcome(status="healthy", latency_ms=latency_ms, detail=None)


async def check_database(
    bind: Engine | Connection, timeout_seconds: float
) -> ProbeOutcome:
    """Probe PostgreSQL with a hard upper bound on wall-clock time."""

    started = time.perf_counter()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(probe_database, bind, timeout_seconds),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=_elapsed_ms(started),
            detail="database_timeout",
        )
    except Exception:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=_elapsed_ms(started),
            detail="database_unavailable",
        )


async def check_agent_service(
    client: AgentServiceClient | None,
    timeout_seconds: float,
) -> ProbeOutcome:
    """Probe Agent Service ``GET /health`` with a hard upper bound."""

    if client is None:
        return ProbeOutcome(status="unhealthy", detail="agent_not_configured")

    started = time.perf_counter()
    try:
        response = await asyncio.wait_for(
            client.check_health(timeout_seconds=timeout_seconds),
            timeout=timeout_seconds + 0.5,
        )
    except (asyncio.TimeoutError, AgentServiceTimeoutError):
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=_elapsed_ms(started),
            detail="agent_timeout",
        )
    except Exception:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=_elapsed_ms(started),
            detail="agent_unavailable",
        )

    latency_ms = _elapsed_ms(started)
    if response.status_code != 200:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=latency_ms,
            detail="agent_unexpected_status",
        )

    try:
        body = response.json()
    except ValueError:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=latency_ms,
            detail="agent_invalid_response",
        )

    if (
        not isinstance(body, dict)
        or body.get("service") != AGENT_HEALTH_EXPECTED_SERVICE
    ):
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=latency_ms,
            detail="agent_invalid_response",
        )
    if body.get("status") != AGENT_HEALTH_EXPECTED_STATUS:
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=latency_ms,
            detail="agent_not_healthy",
        )

    if latency_ms > AGENT_DEGRADED_LATENCY_MS:
        return ProbeOutcome(
            status="degraded", latency_ms=latency_ms, detail="agent_slow"
        )
    return ProbeOutcome(status="healthy", latency_ms=latency_ms, detail=None)


def check_agent_connection(agent_outcome: ProbeOutcome) -> ProbeOutcome:
    """Report whether the Backend can actually use the Agent Service.

    The Agent Service must answer its health probe, and the Backend must hold a
    configured shared credential; without it every protected workflow call
    fails before leaving the Backend. This check does not invoke a workflow,
    because a workflow call would reach the LLM provider.
    """

    if agent_outcome.status == "unhealthy":
        return ProbeOutcome(
            status="unhealthy",
            latency_ms=agent_outcome.latency_ms,
            detail=agent_outcome.detail,
        )

    secret = load_agent_service_shared_secret()
    if secret is None or not secret.get_secret_value().strip():
        return ProbeOutcome(
            status="degraded",
            latency_ms=agent_outcome.latency_ms,
            detail="agent_auth_not_configured",
        )

    return ProbeOutcome(
        status=agent_outcome.status,
        latency_ms=agent_outcome.latency_ms,
        detail=agent_outcome.detail,
    )


def overall_status(services: TechnicalServiceHealth) -> ServiceStatus:
    """Aggregate service states: any unhealthy wins, then any degraded."""

    statuses = (
        services.backend.status,
        services.postgresql.status,
        services.agent_service.status,
        services.agent_connection.status,
    )
    if "unhealthy" in statuses:
        return "unhealthy"
    if "degraded" in statuses:
        return "degraded"
    return "healthy"


@dataclass(frozen=True)
class HealthSnapshot:
    """Everything the health and diagnostics routes need to respond."""

    status: ServiceStatus
    checked_at: datetime
    duration_ms: float
    services: TechnicalServiceHealth


# Last observed status per probed dependency. Used only to detect transitions,
# so a dependency that stays down does not add an event on every health request.
_last_observed_status: dict[str, ServiceStatus] = {}
_transition_lock = threading.Lock()


def reset_availability_transitions() -> None:
    """Forget the last observed statuses. Used by tests, not by the API."""

    with _transition_lock:
        _last_observed_status.clear()


def _record_availability_transition(
    *,
    service: OperationalService,
    category: str,
    status: ServiceStatus,
    detail: HealthDetail | None,
) -> None:
    """Record an event only when a dependency's status actually changed.

    The first observation of a non-healthy dependency counts as a transition,
    because nothing had been observed before and a problem should be visible.
    The first observation of a healthy dependency does not: nothing changed,
    and a fresh process should not open with a "recovered" event. A dependency
    that stays in the same state adds nothing, so polling the health route
    cannot flood the event buffer.
    """

    with _transition_lock:
        previous = _last_observed_status.get(service)
        if previous == status:
            return
        _last_observed_status[service] = status

    if previous is None and status == "healthy":
        return

    if status == "healthy":
        message = f"{service} recovered to healthy"
        severity = "info"
    elif status == "degraded":
        message = f"{service} became degraded: {detail or 'dependency_degraded'}"
        severity = "warning"
    else:
        message = f"{service} became unhealthy: {detail or 'dependency_unavailable'}"
        severity = "error"

    record_operational_event(
        category=category,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
        service=service,
        message=message,
        error_type=detail,
    )


def record_health_transitions(services: TechnicalServiceHealth) -> None:
    """Record availability transitions for the probed dependencies."""

    _record_availability_transition(
        service="postgresql",
        category="database_error",
        status=services.postgresql.status,
        detail=services.postgresql.detail,
    )
    # The Agent Service and the Backend-to-Agent connection are one dependency
    # from the Backend's point of view. Report the worse of the two so a missing
    # credential is not hidden by an otherwise healthy Agent Service.
    agent_status = services.agent_service.status
    agent_detail = services.agent_service.detail
    if services.agent_connection.status == "unhealthy" and agent_status != "unhealthy":
        agent_status = "unhealthy"
        agent_detail = services.agent_connection.detail
    elif services.agent_connection.status == "degraded" and agent_status == "healthy":
        agent_status = "degraded"
        agent_detail = services.agent_connection.detail
    _record_availability_transition(
        service="agent_service",
        category="agent_service_error",
        status=agent_status,
        detail=agent_detail,
    )


async def collect_health(
    engine: Engine | Connection,
    agent_client: AgentServiceClient | None,
    timeout_seconds: float,
) -> HealthSnapshot:
    """Run every probe concurrently and aggregate the result."""

    started = time.perf_counter()
    database_outcome, agent_outcome = await asyncio.gather(
        check_database(engine, timeout_seconds),
        check_agent_service(agent_client, timeout_seconds),
    )
    connection_outcome = check_agent_connection(agent_outcome)

    # The Backend itself is healthy by construction: this handler is running
    # and answering. Its own request latency is reported at the top level.
    backend_outcome = ProbeOutcome(status="healthy", latency_ms=None, detail=None)

    services = TechnicalServiceHealth(
        backend=backend_outcome.as_service_health(),
        postgresql=database_outcome.as_service_health(),
        agent_service=agent_outcome.as_service_health(),
        agent_connection=connection_outcome.as_service_health(),
    )
    record_health_transitions(services)
    return HealthSnapshot(
        status=overall_status(services),
        checked_at=datetime.now(timezone.utc),
        duration_ms=_elapsed_ms(started),
        services=services,
    )
