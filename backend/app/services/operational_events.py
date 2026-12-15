"""Structured operational events for the Technical Support diagnostics surface.

What this is
------------
One bounded, in-process store of recent operational events that the Technical
Support diagnostics API can query. It is *not* a second logging system: every
event is also written through the standard library ``logging`` module, so the
existing stdout log stream keeps working exactly as before, and the event store
is simply a queryable view of the same facts.

Why a store at all
------------------
The Backend's only existing log destination is the process's stdout (uvicorn's
default handler, plus ``logging.basicConfig`` in the two workers). Stdout is not
queryable from an HTTP handler, so a diagnostics API that claimed to read "the
logs" would be reporting something it cannot reach. This module therefore keeps
the most recent events in memory, bounded by
``OPERATIONAL_EVENT_BUFFER_SIZE``, and the API reads from here.

That choice is deliberately the smallest one that works:

* no database table, because no migration, retention rule, or PRD requirement
  establishes one, and a new table would be an undocumented architectural
  decision;
* no external logging platform, for the same reason;
* nothing durable, because nothing in the PRD or the current architecture asks
  for durable retention.

The consequence is honest and documented rather than hidden: the buffer is
per-process and volatile. It is lost on restart, and a second worker process
would keep its own. ``docs``-level trade-offs are reported alongside this
change; durable retention remains an open decision for the team.

Correlation IDs
---------------
Events carry ``correlation_id_fingerprint``, never the raw correlation ID. That
is the convention the Backend already uses for its logs
(``app.core.correlation.correlation_id_fingerprint``), and an existing
integration test asserts that the raw ID never appears in a log record. Lookup
by correlation ID therefore hashes the supplied value and matches on the
fingerprint.

Sensitive data
--------------
Callers pass a *fixed* message chosen by the call site; exception text, request
bodies, headers, and database URLs are never passed in. ``sanitize_operational_text``
is a second line of defence for the values that do get through: it removes the
configured secrets, authorization schemes, ``key=value`` credential pairs, and
long opaque token-like strings, and bounds the message length.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import unquote
from uuid import uuid4

from app.core.config import load_operational_event_buffer_size
from app.core.correlation import (
    correlation_id_fingerprint,
    get_current_correlation_id,
)
from app.schemas.technical import (
    OperationalCategory,
    OperationalService,
    OperationalSeverity,
)

logger = logging.getLogger(__name__)

REDACTED = "[redacted]"
MAX_MESSAGE_LENGTH = 200
MAX_ERROR_TYPE_LENGTH = 100

_LOGGING_LEVELS = {
    "info": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
}

# Authorization schemes this project actually sends: the Backend's bearer
# session token and the Backend-to-Agent service credential.
_AUTHORIZATION_PATTERN = re.compile(r"(?i)\b(bearer|agentservice)\s+\S+")
# ``password=...``, ``token: ...`` and the like, in any casing.
_CREDENTIAL_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(password|passwd|token|secret|authorization|session|session_id|"
    r"api[_-]?key|credential)\b\s*[=:]\s*\S+"
)
# A long unbroken run of token-alphabet characters is treated as an opaque
# credential. Fixed operational messages never contain one.
_OPAQUE_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_\-]{32,}")
_DATABASE_PASSWORD_PATTERN = re.compile(r"://[^:/@]+:([^@]*)@")


@dataclass(frozen=True)
class OperationalEvent:
    """One recorded operational fact, safe to show to Technical Support."""

    event_id: str
    timestamp: datetime
    severity: OperationalSeverity
    service: OperationalService
    category: OperationalCategory
    message: str
    correlation_fingerprint: str | None = None
    http_status: int | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class OperationalEventQuery:
    """Filters and pagination for one diagnostics read."""

    severity: OperationalSeverity | None = None
    service: OperationalService | None = None
    category: OperationalCategory | None = None
    since: datetime | None = None
    until: datetime | None = None
    correlation_fingerprint: str | None = None
    limit: int = 50
    offset: int = 0


class OperationalEventBuffer:
    """A bounded, thread-safe, in-memory ring of recent operational events."""

    def __init__(self, max_size: int) -> None:
        if max_size <= 0:
            raise ValueError("operational event buffer size must be positive")
        self._max_size = max_size
        self._events: deque[OperationalEvent] = deque(maxlen=max_size)
        self._lock = threading.Lock()

    @property
    def max_size(self) -> int:
        return self._max_size

    def add(self, event: OperationalEvent) -> None:
        with self._lock:
            self._events.append(event)

    def snapshot(self) -> tuple[OperationalEvent, ...]:
        with self._lock:
            return tuple(self._events)

    def clear(self) -> None:
        with self._lock:
            self._events.clear()


_buffer = OperationalEventBuffer(load_operational_event_buffer_size())


def clear_operational_events() -> None:
    """Drop every recorded event. Used by tests, not by the API."""

    _buffer.clear()


def operational_event_buffer() -> OperationalEventBuffer:
    """Return the process-wide buffer. Exposed for tests and diagnostics."""

    return _buffer


# A configured value shorter than this is not treated as a secret for the
# purpose of literal substring removal: replacing every occurrence of a short
# string would mangle ordinary words (a one-character database password would
# redact that letter everywhere). Real credentials are far longer.
MINIMUM_SECRET_LENGTH = 4


def _known_secret_values() -> tuple[str, ...]:
    """Return the configured secret values that must never appear in an event.

    Read from the environment rather than from ``settings`` so this module can
    be imported by tests that never load the full application configuration.
    """

    secrets: list[str] = []
    shared = os.getenv("AGENT_SERVICE_SHARED_SECRET", "").strip()
    if len(shared) >= MINIMUM_SECRET_LENGTH:
        secrets.append(shared)
    database_url = os.getenv("DATABASE_URL", "").strip()
    match = _DATABASE_PASSWORD_PATTERN.search(database_url)
    if match:
        password = unquote(match.group(1))
        if len(password) >= MINIMUM_SECRET_LENGTH:
            secrets.append(password)
    return tuple(secrets)


def sanitize_operational_text(value: str | None) -> str | None:
    """Return ``value`` with credentials removed and its length bounded."""

    if value is None:
        return None
    text = value
    for secret in _known_secret_values():
        if secret in text:
            text = text.replace(secret, REDACTED)
    text = _AUTHORIZATION_PATTERN.sub(rf"\1 {REDACTED}", text)
    text = _CREDENTIAL_ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}={REDACTED}", text
    )
    text = _OPAQUE_TOKEN_PATTERN.sub(REDACTED, text)
    if len(text) > MAX_MESSAGE_LENGTH:
        text = text[: MAX_MESSAGE_LENGTH - 3] + "..."
    return text


def _bounded(value: str | None, limit: int) -> str | None:
    if value is None:
        return None
    return value if len(value) <= limit else value[:limit]


def record_operational_event(
    *,
    category: OperationalCategory,
    severity: OperationalSeverity,
    service: OperationalService,
    message: str,
    http_status: int | None = None,
    error_type: str | None = None,
    correlation_id: str | None = None,
) -> OperationalEvent:
    """Record one operational event and write it to the standard log stream.

    ``message`` must be a fixed string chosen by the call site. Never pass
    exception text, a response body, a header value, or a connection string:
    those carry data that must not reach an operational log.
    """

    resolved_correlation_id = correlation_id or get_current_correlation_id()
    event = OperationalEvent(
        event_id=uuid4().hex,
        timestamp=datetime.now(timezone.utc),
        severity=severity,
        service=service,
        category=category,
        message=sanitize_operational_text(message) or "",
        correlation_fingerprint=correlation_id_fingerprint(resolved_correlation_id),
        http_status=http_status,
        error_type=_bounded(
            sanitize_operational_text(error_type), MAX_ERROR_TYPE_LENGTH
        ),
    )

    _buffer.add(event)

    # Scalar extras only, and names that cannot collide with the fields the
    # existing Agent Service logging contract already puts on a record
    # (``operation``, ``correlation_fingerprint``). A dict-valued or colliding
    # extra would break the existing log-shape assertions.
    logger.log(
        _LOGGING_LEVELS[severity],
        event.message,
        extra={
            "operational_event_id": event.event_id,
            "operational_category": event.category,
            "operational_severity": event.severity,
            "operational_service": event.service,
            "operational_http_status": event.http_status,
            "operational_correlation_fingerprint": event.correlation_fingerprint,
            "operational_error_type": event.error_type,
        },
    )
    return event


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _matches(event: OperationalEvent, query: OperationalEventQuery) -> bool:
    if query.severity is not None and event.severity != query.severity:
        return False
    if query.service is not None and event.service != query.service:
        return False
    if query.category is not None and event.category != query.category:
        return False
    if query.correlation_fingerprint is not None and (
        event.correlation_fingerprint != query.correlation_fingerprint
    ):
        return False
    if query.since is not None and event.timestamp < _as_utc(query.since):
        return False
    if query.until is not None and event.timestamp > _as_utc(query.until):
        return False
    return True


def query_operational_events(
    query: OperationalEventQuery,
) -> tuple[tuple[OperationalEvent, ...], int]:
    """Return one page of matching events, newest first, plus the total count."""

    if query.limit <= 0:
        raise ValueError("limit must be positive")
    if query.offset < 0:
        raise ValueError("offset must not be negative")

    events: Iterable[OperationalEvent] = reversed(_buffer.snapshot())
    matched = [event for event in events if _matches(event, query)]
    # Newest first by timestamp. ``reverse`` above already puts a same-instant
    # tie in insertion order, and the sort is stable, so that tie survives.
    matched.sort(key=lambda event: event.timestamp, reverse=True)
    total = len(matched)
    page = matched[query.offset : query.offset + query.limit]
    return tuple(page), total
