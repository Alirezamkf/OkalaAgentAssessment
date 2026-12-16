"""Persist bounded, candidate-authenticated browser events per active attempt."""

from datetime import datetime, timezone
from typing import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.schemas.candidate_attempt_event import CandidateBrowserEventType

MAX_BROWSER_EVENTS_PER_ATTEMPT = 500
_BROWSER_EVENT_TYPES = {
    AttemptEventType.TAB_HIDDEN,
    AttemptEventType.TAB_VISIBLE,
    AttemptEventType.COPY_ATTEMPT,
    AttemptEventType.PASTE_ATTEMPT,
    AttemptEventType.IDLE,
}


class CandidateEventAttemptUnavailableError(Exception):
    """The attempt is absent or no longer active."""


class CandidateEventLimitReachedError(Exception):
    """The attempt has reached its bounded browser-event allowance."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def record_candidate_browser_event(
    db: Session,
    *,
    attempt_id: int,
    event_id: UUID,
    event_type: CandidateBrowserEventType,
    idle_ended: bool = False,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[bool, UUID, datetime | None, int | None]:
    """Append one approved browser event or close its open Idle interval.

    The attempt lock serializes retries and Idle close operations. Event time is
    always backend-owned; client timestamps are neither accepted nor trusted.
    """
    attempt = db.scalar(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
    )
    if attempt is None or attempt.status is not AttemptStatus.IN_PROGRESS:
        raise CandidateEventAttemptUnavailableError()

    now = (now_fn or _utc_now)()
    if now.tzinfo is None or now.utcoffset() is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    events = db.scalars(
        select(AttemptEvent)
        .where(
            AttemptEvent.attempt_id == attempt_id,
            AttemptEvent.event_type.in_(_BROWSER_EVENT_TYPES),
        )
        .order_by(AttemptEvent.id.asc())
    ).all()

    for existing in events:
        metadata = existing.event_metadata or {}
        if str(metadata.get("client_event_id", "")) == str(event_id) or str(
            metadata.get("idle_end_event_id", "")
        ) == str(event_id):
            if existing.event_type.value != event_type.value:
                raise ValueError("Event id was already used for a different event")
            return True, event_id, existing.occurred_at, existing.duration_seconds

    if idle_ended:
        if event_type is not CandidateBrowserEventType.IDLE:
            raise ValueError("Only Idle can be closed")
        open_idle = next(
            (
                row
                for row in reversed(events)
                if row.event_type is AttemptEventType.IDLE
                and (row.event_metadata or {}).get("idle_open") is True
            ),
            None,
        )
        if open_idle is None:
            return False, event_id, None, None
        started = open_idle.occurred_at
        if started.tzinfo is None or started.utcoffset() is None:
            started = started.replace(tzinfo=timezone.utc)
        open_idle.duration_seconds = max(0, int((now - started).total_seconds()))
        metadata = dict(open_idle.event_metadata or {})
        metadata["idle_open"] = False
        metadata["idle_end_event_id"] = str(event_id)
        open_idle.event_metadata = metadata
        db.flush()
        return True, event_id, open_idle.occurred_at, open_idle.duration_seconds

    resolved_type = AttemptEventType(event_type.value)
    if resolved_type not in _BROWSER_EVENT_TYPES:
        raise ValueError("Unsupported browser event")

    if resolved_type is AttemptEventType.IDLE:
        open_idle = next(
            (
                row
                for row in reversed(events)
                if row.event_type is AttemptEventType.IDLE
                and (row.event_metadata or {}).get("idle_open") is True
            ),
            None,
        )
        if open_idle is not None:
            metadata = open_idle.event_metadata or {}
            return True, UUID(metadata["client_event_id"]), open_idle.occurred_at, open_idle.duration_seconds

    if len(events) >= MAX_BROWSER_EVENTS_PER_ATTEMPT:
        raise CandidateEventLimitReachedError()

    db.add(
        AttemptEvent(
            attempt_id=attempt_id,
            event_type=resolved_type,
            occurred_at=now,
            duration_seconds=None,
            event_metadata={
                "client_event_id": str(event_id),
                **({"idle_open": True} if resolved_type is AttemptEventType.IDLE else {}),
            },
        )
    )
    db.flush()
    return True, event_id, now, None
