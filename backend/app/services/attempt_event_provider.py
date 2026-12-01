"""Backend-owned attempt event retrieval and mapping for AI-FR-01 (Issue #35).

Scope
-----
This module is the single place where the event facts behind the Attempt Event
Summary workflow are read from PostgreSQL and mapped to the Backend-local Agent
Service wire contract. It retrieves, validates, orders, and maps. It does not
authorize, does not check attempt existence, does not call the Agent Service,
and persists nothing.

Authorization boundary
----------------------
The caller MUST authorize access before invoking this provider. The API layer
(Issue #37) authenticates the HR admin and confirms the requested attempt is one
that admin may read. This provider neither enforces nor independently verifies
authorization: it trusts the ``attempt_id`` it is handed and never widens it, so
the query is filtered by that single value and cannot return another attempt's
events.

A *nonexistent* attempt ID returns an empty event list, which is a valid
AI-FR-01 outcome, not an error. An attempt ID the caller was not authorized to
read is not detected here and would return that attempt's events, which is
precisely why authorization must happen first. Adding an existence or permission
check here would duplicate the API layer's responsibility.

Data boundary (AI-FR-01 / AI-FR-05)
-----------------------------------
Exactly three facts leave the database: ``event_type``, ``occurred_at``, and
``duration_seconds``. The query projects those columns individually instead of
loading ``AttemptEvent`` entities, so ``id``, ``attempt_id``,
``event_metadata``, and every related table are never materialized: candidate
identity and contact data, exam and question content, answers and answer keys,
recording metadata and paths. ``event_metadata`` is the highest-risk field
because it is unconstrained JSONB; projection removes it rather than filtering
it afterwards.

Contract target
---------------
The output is ``AttemptEventSummaryRequest`` from
``app.integrations.agents.contracts``, the Backend-local mirror of the Issue #32
``AttemptEventSummaryInput``. The Backend must not import across the service
boundary, so the mirror is intentional; ``test_attempt_event_provider`` pins its
field set and enum values so the two cannot drift silently.

Ordering
--------
Events are ordered by ``occurred_at`` ascending, then by ``id`` ascending. The
``id`` tie-break is required, not cosmetic: the wire contract rejects a
non-ascending list, and ``occurred_at`` alone is not a total order, so two
events sharing a timestamp could otherwise swap between calls and make the
payload non-deterministic.
"""

from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.integrations.agents.contracts import (
    AttemptEventRecord,
    AttemptEventSummaryRequest,
    AttemptEventType,
)
from app.models.attempt_event import AttemptEvent

__all__ = [
    "AttemptEventProviderError",
    "InvalidAttemptEventDurationError",
    "UnknownAttemptEventTypeError",
    "build_attempt_event_query",
    "load_attempt_event_summary_request",
    "map_attempt_event_row",
]


class AttemptEventProviderError(RuntimeError):
    """Base class for provider failures that must not reach the Agent Service.

    Messages stay operational and never carry the offending stored value, so a
    malformed row cannot leak assessment data into a log or an error response.
    """

    code = "attempt_event_provider_error"
    message = "Attempt events could not be prepared for summarization."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)


class UnknownAttemptEventTypeError(AttemptEventProviderError):
    """A persisted event type is not one of the twelve approved values.

    Rejected rather than silently excluded. Dropping an event would misstate the
    attempt's log, which AI-FR-01 and PRD section 11.16 forbid.
    """

    code = "attempt_event_unknown_type"
    message = "A persisted attempt event has an unapproved event type."


class InvalidAttemptEventDurationError(AttemptEventProviderError):
    """A persisted duration is negative or not an integer.

    Rejected rather than clamped. ``0`` is a valid measured duration, so
    coercing an invalid value to ``0`` would fabricate a measurement.
    """

    code = "attempt_event_invalid_duration"
    message = "A persisted attempt event has an invalid duration."


def _as_utc(timestamp: datetime) -> datetime:
    """Return ``timestamp`` as an aware UTC datetime for a stable wire form.

    PostgreSQL ``TIMESTAMPTZ`` returns aware values. SQLite has no timezone
    storage and returns naive ones; the only writer of this column is the
    server-side ``now()`` default, so a naive value is read as UTC. That is a
    driver accommodation, not a decision about stored time.

    The instant is preserved exactly. The offset is normalized to UTC because
    PostgreSQL renders ``TIMESTAMPTZ`` in the connection's timezone, so the
    original offset is not stable between connections.
    """

    if timestamp.tzinfo is None or timestamp.utcoffset() is None:
        return timestamp.replace(tzinfo=timezone.utc)
    return timestamp.astimezone(timezone.utc)


def _coerce_event_type(value: object) -> AttemptEventType:
    """Map a stored event type onto the approved twelve-value enum.

    Accepts the ORM enum member or its raw string, and rejects anything else.
    ``TabHidden``, ``TabVisible``, and ``Reentered`` stay three distinct values;
    no event is rewritten into another.
    """

    raw = value.value if isinstance(value, Enum) else value
    try:
        return AttemptEventType(raw)
    except ValueError:
        raise UnknownAttemptEventTypeError() from None


def map_attempt_event_row(
    *,
    event_type: object,
    occurred_at: datetime,
    duration_seconds: object,
) -> AttemptEventRecord:
    """Map one stored event onto the approved AI-FR-01 record.

    Duration is passed through unchanged: a positive integer stays as measured,
    ``0`` stays ``0`` because it is a real measurement, and ``None`` stays
    ``None`` because the duration was not measurable. ``RecordingGap`` needs no
    special case beyond this, since its gap length lives in the same typed
    column and is never read from ``event_metadata``.
    """

    if duration_seconds is not None and (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, int)
        or duration_seconds < 0
    ):
        raise InvalidAttemptEventDurationError()

    return AttemptEventRecord(
        event_type=_coerce_event_type(event_type),
        occurred_at=_as_utc(occurred_at).isoformat(),
        duration_seconds=duration_seconds,
    )


def build_attempt_event_query(attempt_id: int) -> Select:
    """Build the read-only projection for one attempt's events.

    Only the three approved columns are selected, so prohibited fields cannot
    reach the payload through a mapping mistake.
    """

    return (
        select(
            AttemptEvent.event_type,
            AttemptEvent.occurred_at,
            AttemptEvent.duration_seconds,
        )
        .where(AttemptEvent.attempt_id == attempt_id)
        .order_by(AttemptEvent.occurred_at.asc(), AttemptEvent.id.asc())
    )


def load_attempt_event_summary_request(
    db: Session,
    attempt_id: int,
) -> AttemptEventSummaryRequest:
    """Return one attempt's events as the AI-FR-01 Agent Service request.

    The caller must already have authorized access to ``attempt_id``. An attempt
    with no recorded events returns ``{"events": []}``, the explicit empty
    outcome the contract defines; it is not an error.
    """

    try:
        rows = db.execute(build_attempt_event_query(attempt_id)).all()
    except LookupError as exc:
        # The ORM enum is declared with validate_strings=True, so SQLAlchemy
        # rejects an unapproved stored value while it processes the result rows,
        # before the mapping below runs. It raises the built-in ``LookupError``
        # itself, so match that exact type: ``KeyError`` and ``IndexError`` are
        # also ``LookupError`` subclasses, and a genuine database failure must
        # never be reported as an unknown event type. Anything that is not the
        # exact enum lookup error propagates unchanged.
        if type(exc) is not LookupError:
            raise
        raise UnknownAttemptEventTypeError() from None

    return AttemptEventSummaryRequest(
        events=[
            map_attempt_event_row(
                event_type=row.event_type,
                occurred_at=row.occurred_at,
                duration_seconds=row.duration_seconds,
            )
            for row in rows
        ]
    )
