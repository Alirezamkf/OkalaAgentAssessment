"""Prepare exam-scoped AI-FR-04 reporting input for the Agent Service.

This module deliberately stops before calling the Agent Service. It classifies
locally, reads only aggregates for the selected exam, and returns the strict
Backend-owned wire contract. Candidate identity is never copied into that
contract.
"""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.domain.reporting_category import ReportingCategory
from app.integrations.agents.hr_reporting_contracts import (
    AttemptCountsByStatusInput,
    AttemptCountsByStatusAvailable,
    AttemptStatus as ContractAttemptStatus,
    AttemptStatusCount,
    AttemptCountsByStatusData,
    EmptyReportResult,
    ExamScoreStatisticsAvailable,
    ExamScoreStatisticsData,
    ExamScoreStatisticsEmpty,
    ExamScoreStatisticsInput,
    HighestEventCountAvailable,
    HighestEventCountData,
    HighestEventCountInput,
    NaturalLanguageReportingInput,
    RecordingCompletenessAvailable,
    RecordingCompletenessData,
    RecordingCompletenessInput,
    RecordingCompletenessStatus,
    RecordingStatusCount,
)
from app.models.assessment_attempt import AttemptStatus
from app.models.exam import Exam
from app.schemas.exam_attempt_listing import RecordingCompleteness
from app.services.exam_attempt_listing import list_exam_attempts
from app.services.exam_score_statistics import load_exam_score_statistics
from app.services.highest_event_count_report import load_highest_event_count_report
from app.services.hr_query_classifier import (
    ClassificationOutcome,
    ClassificationResult,
    UNSUPPORTED_QUERY_MESSAGE,
    classify_hr_query,
)
from app.services.user_session import AuthenticatedUser


AMBIGUOUS_QUERY_MESSAGE = "لطفاً فقط درباره یکی از گزارش‌های پشتیبانی‌شده سؤال کنید."
_ALLOWED_ROLES = frozenset(HRRole)


class HRReportingAccessDeniedError(PermissionError):
    """The supplied authenticated identity is not an allowed HR role."""


class HRReportingExamNotFoundError(LookupError):
    """The selected exam does not exist."""


@dataclass(frozen=True)
class HRReportingPreparation:
    """A local classification outcome and, when supported, its safe payload."""

    classification: ClassificationResult
    reporting_input: NaturalLanguageReportingInput | None = None
    controlled_message: str | None = None


def prepare_hr_reporting(
    db: Session,
    *,
    message: str,
    exam_id: int,
    identity: AuthenticatedUser,
) -> HRReportingPreparation:
    """Classify one HR question and prepare a report scoped to ``exam_id``.

    ``identity`` must be the result of the existing ``validate_user_session``
    flow. This service checks the role again at its boundary, but intentionally
    does not accept or trust a raw session token. The API layer remains
    responsible for resolving that token through that validator.
    """

    if not isinstance(identity, AuthenticatedUser) or identity.role not in {
        role.value for role in _ALLOWED_ROLES
    }:
        raise HRReportingAccessDeniedError("HR reporting access is not allowed")
    if not isinstance(exam_id, int) or isinstance(exam_id, bool) or exam_id <= 0:
        raise HRReportingExamNotFoundError("The selected exam is unavailable")
    if not isinstance(message, str) or not message.strip():
        raise ValueError("message must contain non-whitespace text")

    # Do this before classification or querying report data. The ID is only a
    # selector; a persisted exam must exist before any scoped loader is called.
    if db.get(Exam, exam_id) is None:
        raise HRReportingExamNotFoundError("The selected exam is unavailable")

    classification = classify_hr_query(message)
    if classification.outcome is ClassificationOutcome.UNSUPPORTED:
        return HRReportingPreparation(
            classification=classification,
            controlled_message=classification.message or UNSUPPORTED_QUERY_MESSAGE,
        )
    if classification.outcome is ClassificationOutcome.AMBIGUOUS:
        return HRReportingPreparation(
            classification=classification,
            controlled_message=AMBIGUOUS_QUERY_MESSAGE,
        )

    category = classification.category
    if category is None:  # defensive guard for the classifier's invariant
        raise RuntimeError("Supported classification has no reporting category")
    report_input = _load_report(db, exam_id, category)
    return HRReportingPreparation(
        classification=classification,
        reporting_input=report_input,
    )


def _load_report(
    db: Session,
    exam_id: int,
    category: ReportingCategory,
) -> NaturalLanguageReportingInput:
    if category is ReportingCategory.ATTEMPT_COUNTS_BY_STATUS:
        # The existing status aggregate is intentionally global. Reuse the
        # established per-exam listing predicate, then project only status
        # counts into the Agent contract.
        attempts = list_exam_attempts(db, exam_id=exam_id)
        counts = {status: 0 for status in AttemptStatus}
        for attempt in attempts:
            counts[attempt.status] += 1
        result = AttemptCountsByStatusAvailable(
            state="available",
            data=AttemptCountsByStatusData(
                status_counts=[
                    AttemptStatusCount(
                        status=ContractAttemptStatus(status.value),
                        count=counts[status],
                    )
                    for status in AttemptStatus
                ]
            ),
        )
        return NaturalLanguageReportingInput(
            root=AttemptCountsByStatusInput(
                category=category.value,
                result=result,
            )
        )

    if category is ReportingCategory.EXAM_SCORE_STATISTICS:
        stats = load_exam_score_statistics(db, exam_id)
        if stats.state == "empty":
            result = ExamScoreStatisticsEmpty(
                state="empty", eligible_finalized_score_count=0
            )
        else:
            result = ExamScoreStatisticsAvailable(
                state="available",
                data=ExamScoreStatisticsData(
                    eligible_finalized_score_count=stats.eligible_finalized_score_count,
                    average_score=stats.average_score,
                    minimum_score=stats.minimum_score,
                    maximum_score=stats.maximum_score,
                ),
            )
        return NaturalLanguageReportingInput(
            root=ExamScoreStatisticsInput(category=category.value, result=result)
        )

    if category is ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT:
        report = load_highest_event_count_report(db, exam_id=exam_id)
        if report.state == "empty":
            result = EmptyReportResult(state="empty")
        else:
            result = HighestEventCountAvailable(
                state="available",
                data=HighestEventCountData(
                    maximum_recorded_event_count=report.maximum_recorded_event_count,
                    tied_attempt_count=report.tied_attempt_count,
                ),
            )
        return NaturalLanguageReportingInput(
            root=HighestEventCountInput(category=category.value, result=result)
        )

    if category is ReportingCategory.RECORDING_COMPLETENESS:
        # This established listing owns the persisted recording classification
        # (Complete / Incomplete / None). Aggregate its enum values only; names,
        # contact details, IDs, event details and decisions are not serialized.
        attempts = list_exam_attempts(db, exam_id=exam_id)
        if not attempts:
            result = EmptyReportResult(state="empty")
        else:
            counts = {value: 0 for value in RecordingCompleteness}
            for attempt in attempts:
                counts[attempt.recording_completeness] += 1
            result = RecordingCompletenessAvailable(
                state="available",
                data=RecordingCompletenessData(
                    recording_counts=[
                        RecordingStatusCount(
                            status=RecordingCompletenessStatus(
                                "No Recording"
                                if value is RecordingCompleteness.NONE
                                else value.value
                            ),
                            count=counts[value],
                        )
                        for value in RecordingCompleteness
                    ]
                ),
            )
        return NaturalLanguageReportingInput(
            root=RecordingCompletenessInput(category=category.value, result=result)
        )

    raise ValueError("Unsupported AI-FR-04 reporting category")
