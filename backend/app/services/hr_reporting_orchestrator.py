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
)
from app.models.exam import Exam
from app.services.attempt_status_counts import load_attempt_status_counts
from app.services.exam_score_statistics import load_exam_score_statistics
from app.services.highest_event_count_report import load_highest_event_count_report
from app.services.highest_event_count_report import HighestEventCountReport
from app.services.hr_query_classifier import (
    ClassificationOutcome,
    ClassificationResult,
    UNSUPPORTED_QUERY_MESSAGE,
    classify_hr_query,
)
from app.services.user_session import AuthenticatedUser


RECORDING_REPORT_BLOCKED_MESSAGE = (
    "گزارش ضبط ناقص تا زمان تأیید قواعد طبقه‌بندی وضعیت ضبط در دسترس نیست."
)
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
    report_attempt_ids: tuple[int, ...] = ()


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
            controlled_message=UNSUPPORTED_QUERY_MESSAGE,
        )

    category = classification.category
    if category is None:  # defensive guard for the classifier's invariant
        raise RuntimeError("Supported classification has no reporting category")
    if category is ReportingCategory.RECORDING_COMPLETENESS:
        # Issue #48 remains blocked: the product has not approved how persisted
        # lifecycle states map to the three report states. Do not publish the
        # listing service's current derived classification as an AI-FR-04 result.
        return HRReportingPreparation(
            classification=classification,
            controlled_message=RECORDING_REPORT_BLOCKED_MESSAGE,
        )
    highest_event_report: HighestEventCountReport | None = None
    if category is ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT:
        highest_event_report = load_highest_event_count_report(db, exam_id=exam_id)
    report_input = _load_report(
        db, exam_id, category, highest_event_report=highest_event_report
    )
    return HRReportingPreparation(
        classification=classification,
        reporting_input=report_input,
        report_attempt_ids=(
            highest_event_report.tied_attempt_ids
            if highest_event_report is not None
            else ()
        ),
    )


def _load_report(
    db: Session,
    exam_id: int,
    category: ReportingCategory,
    *,
    highest_event_report: HighestEventCountReport | None = None,
) -> NaturalLanguageReportingInput:
    if category is ReportingCategory.ATTEMPT_COUNTS_BY_STATUS:
        # Use the grouped SQL aggregate to avoid materializing attempt and
        # candidate details. AI-FR-04 requests are always scoped to one exam.
        status_counts = load_attempt_status_counts(db, exam_id=exam_id)
        result = AttemptCountsByStatusAvailable(
            state="available",
            data=AttemptCountsByStatusData(
                status_counts=[
                    AttemptStatusCount(
                        status=ContractAttemptStatus(item.status.value),
                        count=item.count,
                    )
                    for item in status_counts.status_counts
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
        report = highest_event_report or load_highest_event_count_report(
            db, exam_id=exam_id
        )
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

    raise ValueError("Unsupported AI-FR-04 reporting category")
