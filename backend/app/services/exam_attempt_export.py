"""Prepare HR-authorized assessment attempt data for FR-28 Excel export.

This service returns structured values only. Workbook formatting and HTTP/file
delivery belong to separate layers. It delegates attempt filtering and the
approved recording/event-count classifications to the existing listing
service, then bulk-loads only the individual event fields FR-28 permits.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus, HRDecision
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.candidate import Candidate
from app.services.exam_attempt_listing import (
    DecisionAdministrator,
    ExamAttemptListingNotFoundError,
    RecordingCompleteness,
    list_exam_attempts,
)

EXPORT_TIMEZONE = ZoneInfo("Asia/Tehran")


@dataclass(frozen=True)
class ExportEventDetail:
    """One approved persisted event, excluding arbitrary event metadata."""

    event_id: int
    event_type: AttemptEventType
    occurred_at: datetime
    duration_seconds: int | None


@dataclass(frozen=True)
class ExportAttemptItem:
    """HR-permitted attempt fields and per-event details for one export row."""

    attempt_id: int
    candidate_id: int
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: AttemptStatus
    started_at: datetime | None
    completed_at: datetime | None
    net_duration_seconds: int | None
    official_score: Decimal | None
    max_score: Decimal | None
    recording_completeness: RecordingCompleteness
    total_event_count: int
    tab_hidden_count: int
    tab_visible_count: int
    copy_attempt_count: int
    paste_attempt_count: int
    idle_count: int
    hr_decision: HRDecision
    hr_decided_by: DecisionAdministrator | None
    hr_decision_updated_at: datetime | None
    events: tuple[ExportEventDetail, ...]


@dataclass(frozen=True)
class ExamAttemptExportData:
    """Structured export data for one exam; no workbook or file is created."""

    exam_id: int
    attempts: tuple[ExportAttemptItem, ...]


@dataclass(frozen=True)
class ExamAttemptEventsExportData:
    """Approved events for exactly one attempt within its exam context."""

    exam_id: int
    attempt_id: int
    candidate_id: int
    first_name: str
    last_name: str
    events: tuple[ExportEventDetail, ...]


def _to_export_timezone(value: datetime | None) -> datetime | None:
    """Interpret naive database timestamps as UTC and convert them to Tehran."""

    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(EXPORT_TIMEZONE)


def _event_details_by_attempt(
    db: Session,
    attempt_ids: Iterable[int],
) -> dict[int, tuple[ExportEventDetail, ...]]:
    """Bulk-read approved event fields only; never select event_metadata."""

    ids = tuple(attempt_ids)
    if not ids:
        return {}

    rows = db.execute(
        select(
            AttemptEvent.attempt_id,
            AttemptEvent.id,
            AttemptEvent.event_type,
            AttemptEvent.occurred_at,
            AttemptEvent.duration_seconds,
        )
        .where(AttemptEvent.attempt_id.in_(ids))
        .order_by(
            AttemptEvent.attempt_id.asc(),
            AttemptEvent.occurred_at.asc(),
            AttemptEvent.id.asc(),
        )
    ).all()

    grouped: dict[int, list[ExportEventDetail]] = {}
    for row in rows:
        try:
            event_type = (
                row.event_type
                if isinstance(row.event_type, AttemptEventType)
                else AttemptEventType(row.event_type)
            )
        except (TypeError, ValueError):
            raise ValueError(
                "a persisted attempt event has an unapproved event type"
            ) from None

        duration = row.duration_seconds
        if duration is not None and (
            not isinstance(duration, int) or isinstance(duration, bool) or duration < 0
        ):
            raise ValueError("a persisted attempt event has an invalid duration")

        grouped.setdefault(row.attempt_id, []).append(
            ExportEventDetail(
                event_id=row.id,
                event_type=event_type,
                occurred_at=_to_export_timezone(row.occurred_at),
                duration_seconds=duration,
            )
        )

    return {attempt_id: tuple(events) for attempt_id, events in grouped.items()}


def prepare_exam_attempt_export(
    db: Session,
    *,
    exam_id: int,
    status: AttemptStatus | str | None = None,
    recording_completeness: RecordingCompleteness | str | None = None,
    hr_decision: HRDecision | str | None = None,
) -> ExamAttemptExportData:
    """Prepare FR-28 export rows using the same filters and classifications as HR listing.

    The caller must authenticate and authorize HR before invoking this service.
    This function is read-only, does not calculate scores, and never selects
    candidate answers, question/answer keys, recording bytes, storage references,
    or arbitrary event metadata.
    """

    items = list_exam_attempts(
        db,
        exam_id=exam_id,
        status=status,
        recording_completeness=recording_completeness,
        hr_decision=hr_decision,
    )
    event_map = _event_details_by_attempt(db, (item.attempt_id for item in items))

    rows = tuple(
        ExportAttemptItem(
            attempt_id=item.attempt_id,
            candidate_id=item.candidate_id,
            first_name=item.first_name,
            last_name=item.last_name,
            email=item.email,
            phone=item.phone,
            status=item.status,
            started_at=_to_export_timezone(item.started_at),
            completed_at=_to_export_timezone(item.completed_at),
            net_duration_seconds=item.net_duration_seconds,
            official_score=item.official_score,
            max_score=item.max_score,
            recording_completeness=item.recording_completeness,
            total_event_count=item.event_counts.total_event_count,
            tab_hidden_count=item.event_counts.tab_hidden_count,
            tab_visible_count=item.event_counts.tab_visible_count,
            copy_attempt_count=item.event_counts.copy_attempt_count,
            paste_attempt_count=item.event_counts.paste_attempt_count,
            idle_count=item.event_counts.idle_count,
            hr_decision=item.hr_decision,
            hr_decided_by=item.hr_decided_by,
            hr_decision_updated_at=_to_export_timezone(
                item.hr_decision_updated_at
            ),
            events=event_map.get(item.attempt_id, ()),
        )
        for item in items
    )
    return ExamAttemptExportData(exam_id=exam_id, attempts=rows)


def prepare_attempt_events_export(
    db: Session,
    *,
    exam_id: int,
    attempt_id: int,
) -> ExamAttemptEventsExportData:
    """Return all approved event fields for one validated exam/attempt pair."""

    attempt = db.execute(
        select(
            AssessmentAttempt.id,
            AssessmentAttempt.exam_id,
            AssessmentAttempt.candidate_id,
            Candidate.first_name,
            Candidate.last_name,
        )
        .join(Candidate, Candidate.id == AssessmentAttempt.candidate_id)
        .where(
            AssessmentAttempt.exam_id == exam_id,
            AssessmentAttempt.id == attempt_id,
        )
    ).one_or_none()
    if attempt is None:
        raise ExamAttemptListingNotFoundError(
            f"Attempt {attempt_id} does not exist in exam {exam_id}"
        )

    events = _event_details_by_attempt(db, (attempt.id,)).get(attempt.id, ())
    return ExamAttemptEventsExportData(
        exam_id=attempt.exam_id,
        attempt_id=attempt.id,
        candidate_id=attempt.candidate_id,
        first_name=attempt.first_name,
        last_name=attempt.last_name,
        events=events,
    )


__all__ = [
    "ExamAttemptEventsExportData",
    "ExamAttemptExportData",
    "ExportAttemptItem",
    "ExportEventDetail",
    "ExamAttemptListingNotFoundError",
    "prepare_attempt_events_export",
    "prepare_exam_attempt_export",
]
