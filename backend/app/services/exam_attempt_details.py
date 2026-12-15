"""Read-only HR details for one assessment attempt (Issue #170)."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus, HRDecision
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.candidate import Candidate
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.models.user import User
from app.schemas.recording_session import RECORDING_SOURCES
from app.services.exam_attempt_listing import (
    AttemptEventCounts,
    DecisionAdministrator,
    ExamAttemptListingError,
    _as_utc,
    _net_duration_seconds,
    _recording_pause_spans,
    _utc_now,
)

__all__ = [
    "AttemptDetailsEvent",
    "AttemptDetailsRecording",
    "AssessmentAttemptDetails",
    "ExamAttemptDetailsNotFoundError",
    "get_assessment_attempt_details",
]


class ExamAttemptDetailsNotFoundError(ExamAttemptListingError):
    """The attempt does not exist in the requested exam context."""


@dataclass(frozen=True)
class AttemptDetailsEvent:
    """Approved event fields; event metadata is intentionally not exposed."""

    event_id: int
    event_type: AttemptEventType
    occurred_at: datetime
    duration_seconds: int | None


@dataclass(frozen=True)
class AttemptDetailsRecording:
    """HR-visible recording metadata without the private storage location."""

    recording_id: int
    source: str
    status: RecordingStatus
    started_at: datetime | None
    ended_at: datetime | None
    file_size_bytes: int | None
    media_type: str | None


@dataclass(frozen=True)
class AssessmentAttemptDetails:
    """Persisted HR-visible attempt details and their associated records."""

    attempt_id: int
    exam_id: int
    candidate_id: int
    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    status: AttemptStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    net_duration_seconds: int | None
    official_score: Decimal | None
    max_score: Decimal | None
    recording_completeness: str
    recordings: tuple[AttemptDetailsRecording, ...]
    event_counts: AttemptEventCounts
    events: tuple[AttemptDetailsEvent, ...]
    hr_decision: HRDecision
    hr_decided_by: DecisionAdministrator | None
    hr_decision_updated_at: datetime | None


_COUNTED_EVENT_TYPES = {
    AttemptEventType.TAB_HIDDEN: "tab_hidden_count",
    AttemptEventType.TAB_VISIBLE: "tab_visible_count",
    AttemptEventType.COPY_ATTEMPT: "copy_attempt_count",
    AttemptEventType.PASTE_ATTEMPT: "paste_attempt_count",
    AttemptEventType.IDLE: "idle_count",
}
_REQUIRED_SOURCES = tuple(source.value for source in RECORDING_SOURCES)


def get_assessment_attempt_details(
    db: Session,
    *,
    exam_id: int,
    attempt_id: int,
    now_fn=None,
) -> AssessmentAttemptDetails:
    """Return one attempt's details, scoped to its exam, using persisted values.

    No ORM entity is materialized. The projections deliberately omit candidate
    answers, question content, invitation tokens, account secrets, recording
    storage references, and event metadata. The caller owns the transaction.
    """

    row = db.execute(
        select(
            AssessmentAttempt.id.label("attempt_id"),
            AssessmentAttempt.exam_id,
            AssessmentAttempt.candidate_id,
            AssessmentAttempt.status,
            AssessmentAttempt.created_at,
            AssessmentAttempt.started_at,
            AssessmentAttempt.completed_at,
            AssessmentAttempt.official_score,
            AssessmentAttempt.max_score,
            AssessmentAttempt.hr_decision,
            AssessmentAttempt.hr_decided_by_id,
            AssessmentAttempt.hr_decision_updated_at,
            Candidate.first_name,
            Candidate.last_name,
            Candidate.email,
            Candidate.phone,
            User.first_name.label("decided_by_first_name"),
            User.last_name.label("decided_by_last_name"),
        )
        .join(Candidate, Candidate.id == AssessmentAttempt.candidate_id)
        .outerjoin(User, User.id == AssessmentAttempt.hr_decided_by_id)
        .where(
            AssessmentAttempt.id == attempt_id,
            AssessmentAttempt.exam_id == exam_id,
        )
    ).one_or_none()
    if row is None:
        raise ExamAttemptDetailsNotFoundError(
            f"Attempt {attempt_id} does not exist in exam {exam_id}"
        )

    recordings_rows = db.execute(
        select(
            RecordingMetadata.id,
            RecordingMetadata.source,
            RecordingMetadata.status,
            RecordingMetadata.started_at,
            RecordingMetadata.ended_at,
            RecordingMetadata.file_size_bytes,
            RecordingMetadata.media_type,
        )
        .where(RecordingMetadata.attempt_id == attempt_id)
        .order_by(RecordingMetadata.source.asc())
    ).all()
    recordings = tuple(
        AttemptDetailsRecording(
            recording_id=item.id,
            source=item.source,
            status=item.status,
            started_at=_as_utc(item.started_at) if item.started_at else None,
            ended_at=_as_utc(item.ended_at) if item.ended_at else None,
            file_size_bytes=item.file_size_bytes,
            media_type=item.media_type,
        )
        for item in recordings_rows
    )
    recording_by_source = {item.source: item for item in recordings}
    if not recordings:
        completeness = "None"
    elif all(
        source in recording_by_source
        and recording_by_source[source].status is RecordingStatus.COMPLETED
        for source in _REQUIRED_SOURCES
    ):
        completeness = "Complete"
    else:
        completeness = "Incomplete"

    event_rows = db.execute(
        select(
            AttemptEvent.id,
            AttemptEvent.event_type,
            AttemptEvent.occurred_at,
            AttemptEvent.duration_seconds,
        )
        .where(AttemptEvent.attempt_id == attempt_id)
        .order_by(AttemptEvent.occurred_at.asc(), AttemptEvent.id.asc())
    ).all()
    counts = {name: 0 for name in _COUNTED_EVENT_TYPES.values()}
    for item in event_rows:
        field = _COUNTED_EVENT_TYPES.get(item.event_type)
        if field is not None:
            counts[field] += 1
    event_counts = AttemptEventCounts(
        total_event_count=len(event_rows),
        tab_hidden_count=counts["tab_hidden_count"],
        tab_visible_count=counts["tab_visible_count"],
        copy_attempt_count=counts["copy_attempt_count"],
        paste_attempt_count=counts["paste_attempt_count"],
        idle_count=counts["idle_count"],
    )
    events = tuple(
        AttemptDetailsEvent(
            event_id=item.id,
            event_type=item.event_type,
            occurred_at=_as_utc(item.occurred_at),
            duration_seconds=item.duration_seconds,
        )
        for item in event_rows
    )

    pauses = _recording_pause_spans(db, [attempt_id]).get(attempt_id, [])
    net_duration = _net_duration_seconds(
        started_at=_as_utc(row.started_at) if row.started_at else None,
        completed_at=_as_utc(row.completed_at) if row.completed_at else None,
        status=row.status,
        spans=pauses,
        now=_as_utc((now_fn or _utc_now)()),
    )

    administrator = None
    if (
        row.hr_decision is not HRDecision.UNSET
        and row.hr_decided_by_id is not None
        and isinstance(row.decided_by_first_name, str)
        and isinstance(row.decided_by_last_name, str)
    ):
        administrator = DecisionAdministrator(
            user_id=row.hr_decided_by_id,
            first_name=row.decided_by_first_name,
            last_name=row.decided_by_last_name,
        )

    return AssessmentAttemptDetails(
        attempt_id=row.attempt_id,
        exam_id=row.exam_id,
        candidate_id=row.candidate_id,
        first_name=row.first_name,
        last_name=row.last_name,
        email=row.email,
        phone=row.phone,
        status=row.status,
        created_at=_as_utc(row.created_at),
        started_at=_as_utc(row.started_at) if row.started_at else None,
        completed_at=_as_utc(row.completed_at) if row.completed_at else None,
        net_duration_seconds=net_duration,
        official_score=row.official_score,
        max_score=row.max_score,
        recording_completeness=completeness,
        recordings=recordings,
        event_counts=event_counts,
        events=events,
        hr_decision=row.hr_decision,
        hr_decided_by=administrator,
        hr_decision_updated_at=(
            _as_utc(row.hr_decision_updated_at)
            if row.hr_decision_updated_at
            else None
        ),
    )
