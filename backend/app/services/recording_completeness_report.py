"""Backend-owned recording completeness report for AI-FR-04 category 4.

The report reads existing assessment_attempts and recording_metadata rows only.
It does not add persistence, mutate recording state, or expose recording paths.
Only terminal attempts are assessed: a Not Started or In Progress attempt may
legitimately have Pending/Starting/Recording metadata and is not yet incomplete.

For each terminal attempt:
- no metadata rows means No Recording;
- both required sources (webcam and screen) in Completed means Complete;
- any persisted metadata without both completed sources means Incomplete.

The three states are always counted separately. Attempt identifiers for the
Incomplete state remain Backend-only and are never included in the Agent payload.
"""

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.recording_metadata import RecordingMetadata, RecordingStatus
from app.schemas.recording_session import RECORDING_SOURCES

__all__ = [
    "AVAILABLE_STATE",
    "EMPTY_STATE",
    "RecordingCompletenessReport",
    "UnknownRecordingReportValueError",
    "build_recording_completeness_query",
    "load_recording_completeness_report",
]

AVAILABLE_STATE = "available"
EMPTY_STATE = "empty"
TERMINAL_ATTEMPT_STATUSES = (
    AttemptStatus.SUBMITTED,
    AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED,
    AttemptStatus.CANCELLED,
)
REQUIRED_SOURCES = tuple(source.value for source in RECORDING_SOURCES)
RECORDING_STATES = ("Complete", "No Recording", "Incomplete")


class UnknownRecordingReportValueError(RuntimeError):
    """Persisted recording metadata cannot be classified safely."""

    code = "recording_report_unknown_value"
    message = "Persisted recording metadata contains an unapproved value."

    def __init__(self) -> None:
        super().__init__(self.message)


@dataclass(frozen=True)
class RecordingCompletenessReport:
    """Aggregate recording states plus Backend-only incomplete attempt IDs."""

    state: str
    complete_count: int = 0
    no_recording_count: int = 0
    incomplete_count: int = 0
    incomplete_attempt_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.state not in (AVAILABLE_STATE, EMPTY_STATE):
            raise ValueError("unknown recording report state")
        counts = (self.complete_count, self.no_recording_count, self.incomplete_count)
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in counts):
            raise ValueError("recording counts must be non-negative integers")
        if not isinstance(self.incomplete_attempt_ids, tuple):
            raise ValueError("incomplete_attempt_ids must be a tuple")
        if any(isinstance(value, bool) or not isinstance(value, int) or value <= 0 for value in self.incomplete_attempt_ids):
            raise ValueError("attempt identifiers must be positive integers")
        if tuple(sorted(set(self.incomplete_attempt_ids))) != self.incomplete_attempt_ids:
            raise ValueError("attempt identifiers must be unique and ordered")
        if self.incomplete_count != len(self.incomplete_attempt_ids):
            raise ValueError("incomplete count must match Backend-only identifiers")
        if self.state == EMPTY_STATE and (any(counts) or self.incomplete_attempt_ids):
            raise ValueError("an empty report cannot carry counts or identifiers")

    def as_payload(self) -> dict[str, object]:
        """Return only the Issue #43 aggregate contract; never include IDs."""
        if self.state == EMPTY_STATE:
            return {"state": EMPTY_STATE}
        return {
            "state": AVAILABLE_STATE,
            "data": {
                "recording_counts": [
                    {"status": "Complete", "count": self.complete_count},
                    {"status": "No Recording", "count": self.no_recording_count},
                    {"status": "Incomplete", "count": self.incomplete_count},
                ]
            },
        }


def build_recording_completeness_query() -> Select:
    """Select only terminal attempt IDs and recording source/status pairs."""
    return (
        select(AssessmentAttempt.id, RecordingMetadata.source, RecordingMetadata.status)
        .outerjoin(
            RecordingMetadata,
            RecordingMetadata.attempt_id == AssessmentAttempt.id,
        )
        .where(AssessmentAttempt.status.in_(TERMINAL_ATTEMPT_STATUSES))
        .order_by(AssessmentAttempt.id, RecordingMetadata.source)
    )


def _stored_enum_value(value: object, enum_type: type[Enum]) -> str:
    raw = value.value if isinstance(value, Enum) else value
    try:
        return enum_type(raw).value
    except (TypeError, ValueError):
        raise UnknownRecordingReportValueError() from None


def load_recording_completeness_report(db: Session) -> RecordingCompletenessReport:
    """Classify terminal attempts using existing persisted recording metadata."""
    rows = db.execute(build_recording_completeness_query()).all()
    if not rows:
        return RecordingCompletenessReport(state=EMPTY_STATE)

    per_attempt: dict[int, dict[str, str]] = {}
    for attempt_id, source, status in rows:
        sources = per_attempt.setdefault(attempt_id, {})
        if source is None:
            continue
        if source not in REQUIRED_SOURCES or source in sources:
            raise UnknownRecordingReportValueError()
        sources[source] = _stored_enum_value(status, RecordingStatus)

    complete_ids: list[int] = []
    no_recording_ids: list[int] = []
    incomplete_ids: list[int] = []
    for attempt_id, sources in per_attempt.items():
        if not sources:
            no_recording_ids.append(attempt_id)
        elif (
            set(sources) == set(REQUIRED_SOURCES)
            and all(sources[source] == RecordingStatus.COMPLETED.value for source in REQUIRED_SOURCES)
        ):
            complete_ids.append(attempt_id)
        else:
            incomplete_ids.append(attempt_id)

    return RecordingCompletenessReport(
        state=AVAILABLE_STATE,
        complete_count=len(complete_ids),
        no_recording_count=len(no_recording_ids),
        incomplete_count=len(incomplete_ids),
        incomplete_attempt_ids=tuple(sorted(incomplete_ids)),
    )
