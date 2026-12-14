"""Dispatch one supported HR reporting category to one calculator (Issue #49)."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from app.domain.reporting_category import ReportingCategory
from app.services.attempt_status_counts import load_attempt_status_counts
from app.services.exam_score_statistics import load_exam_score_statistics
from app.services.highest_event_count_report import load_highest_event_count_report
from app.services.recording_completeness_report import load_recording_completeness_report


class ReportingDispatchError(ValueError):
    """A report category or its required parameters are invalid."""


@dataclass(frozen=True)
class DispatchedReport:
    category: ReportingCategory
    result: dict[str, Any]
    # These identifiers are Backend-only and must never be serialized to Agent.
    related_attempt_ids: tuple[int, ...] = ()


def dispatch_hr_report(
    db: Session,
    category: ReportingCategory,
    *,
    exam_id: int | None = None,
) -> DispatchedReport:
    """Invoke exactly one deterministic calculator and return its strict payload."""
    if not isinstance(category, ReportingCategory):
        raise ReportingDispatchError("Unsupported reporting category")

    if category is ReportingCategory.ATTEMPT_COUNTS_BY_STATUS:
        if exam_id is not None:
            raise ReportingDispatchError("This report does not accept an exam reference")
        report = load_attempt_status_counts(db)
        payload = {"state": report.state, "data": report.as_payload()}
        return DispatchedReport(category, payload)

    if category is ReportingCategory.EXAM_SCORE_STATISTICS:
        if isinstance(exam_id, bool) or not isinstance(exam_id, int) or exam_id <= 0:
            raise ReportingDispatchError("An exam reference is required")
        report = load_exam_score_statistics(db, exam_id)
        return DispatchedReport(category, report.as_payload())

    if category is ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT:
        if exam_id is not None and (
            isinstance(exam_id, bool)
            or not isinstance(exam_id, int)
            or exam_id <= 0
        ):
            raise ReportingDispatchError("Invalid exam reference")
        report = load_highest_event_count_report(db, exam_id=exam_id)
        return DispatchedReport(
            category,
            report.as_payload(),
            report.tied_attempt_ids,
        )

    if category is ReportingCategory.RECORDING_COMPLETENESS:
        if exam_id is not None:
            raise ReportingDispatchError("This report does not accept an exam reference")
        report = load_recording_completeness_report(db)
        return DispatchedReport(
            category,
            report.as_payload(),
            report.incomplete_attempt_ids,
        )

    raise ReportingDispatchError("Unsupported reporting category")
