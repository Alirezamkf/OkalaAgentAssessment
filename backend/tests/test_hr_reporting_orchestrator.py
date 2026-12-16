"""Tests for the exam-scoped AI-FR-04 reporting preparation service."""

from decimal import Decimal
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole
from app.domain.reporting_category import ReportingCategory
from app.integrations.agents.hr_reporting_contracts import (
    NaturalLanguageReportingInput,
)
from app.models.assessment_attempt import AttemptStatus
from app.models.exam import Exam
from app.services.attempt_status_counts import AttemptStatusCount, AttemptStatusCounts
from app.services import hr_reporting_orchestrator as orchestrator
from app.services.exam_score_statistics import ExamScoreStatistics
from app.services.highest_event_count_report import HighestEventCountReport
from app.services.user_session import AuthenticatedUser


EXAM_DDL = (
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL, "
    "duration_minutes INTEGER NOT NULL, available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, created_by_hr_user_id INTEGER NOT NULL)"
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(EXAM_DDL)
        connection.exec_driver_sql(
            "INSERT INTO exams VALUES "
            "(10, 'Selected', NULL, 'Published', 25, '2026-01-01', "
            "'2027-01-01', 1), "
            "(20, 'Other', NULL, 'Published', 25, '2026-01-01', "
            "'2027-01-01', 1)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def run(db, message, **kwargs):
    role = kwargs.pop("role", HRRole.HR)
    return orchestrator.prepare_hr_reporting(
        db,
        message=message,
        exam_id=kwargs.pop("exam_id", 10),
        identity=AuthenticatedUser(
            user=SimpleNamespace(id=1),
            role=role.value if isinstance(role, HRRole) else role,
            session=SimpleNamespace(id=1),
        ),
    )


@pytest.mark.parametrize(
    ("message", "category"),
    [
        ("تعداد تلاش‌ها به تفکیک وضعیت", ReportingCategory.ATTEMPT_COUNTS_BY_STATUS),
        ("میانگین نمره آزمون", ReportingCategory.EXAM_SCORE_STATISTICS),
        ("بیشترین تعداد رخداد", ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT),
    ],
)
def test_each_supported_category_returns_valid_contract(db, monkeypatch, message, category):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(status, 1 if status is AttemptStatus.SUBMITTED else 0)
                for status in AttemptStatus
            ),
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_exam_score_statistics",
        lambda _db, exam_id: ExamScoreStatistics(
            state="available",
            eligible_finalized_score_count=1,
            average_score=Decimal("8.00"),
            minimum_score=Decimal("8.00"),
            maximum_score=Decimal("8.00"),
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_highest_event_count_report",
        lambda _db, *, exam_id: HighestEventCountReport(
            state="available",
            maximum_recorded_event_count=2,
            tied_attempt_count=1,
            tied_attempt_ids=(991,),
        ),
    )

    prepared = run(db, message)

    assert prepared.classification.category is category
    assert isinstance(prepared.reporting_input, NaturalLanguageReportingInput)
    assert prepared.reporting_input.root.category == category.value
    assert prepared.controlled_message is None


def test_status_counts_are_exam_scoped_and_do_not_use_global_aggregate(db, monkeypatch):
    calls = []

    def scoped_counts(_db, *, exam_id):
        calls.append(exam_id)
        return AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(
                    status,
                    (1 if status is AttemptStatus.SUBMITTED else 0)
                    if exam_id == 10
                    else (2 if status is AttemptStatus.CANCELLED else 0),
                )
                for status in AttemptStatus
            ),
        )

    monkeypatch.setattr(orchestrator, "load_attempt_status_counts", scoped_counts)

    prepared = run(db, "تعداد تلاش‌ها به تفکیک وضعیت")
    payload = prepared.reporting_input.root.model_dump(mode="json")

    assert calls == [10]
    assert payload["category"] == "attempt_counts_by_status"
    counts = {row["status"]: row["count"] for row in payload["result"]["data"]["status_counts"]}
    assert counts["Submitted"] == 1
    assert counts["Cancelled"] == 0


@pytest.mark.parametrize(
    ("message", "category", "selected_value", "other_exam_value"),
    [
        (
            "تعداد تلاش‌ها به تفکیک وضعیت",
            "attempt_counts_by_status",
            ("Submitted", 1),
            ("Cancelled", 2),
        ),
        (
            "میانگین نمره آزمون",
            "exam_score_statistics",
            ("average_score", "31.00"),
            ("average_score", "91.00"),
        ),
        (
            "بیشترین تعداد رخداد",
            "attempts_with_highest_event_count",
            ("maximum_recorded_event_count", 5),
            ("maximum_recorded_event_count", 99),
        ),
    ],
)
def test_each_category_contains_only_selected_exam_results(
    db, monkeypatch, message, category, selected_value, other_exam_value
):
    def scoped_scores(_db, exam_id):
        score = "31.00" if exam_id == 10 else "91.00"
        return ExamScoreStatistics(
            state="available",
            eligible_finalized_score_count=1 if exam_id == 10 else 2,
            average_score=Decimal(score),
            minimum_score=Decimal(score),
            maximum_score=Decimal(score),
        )

    def scoped_events(_db, *, exam_id):
        return HighestEventCountReport(
            state="available",
            maximum_recorded_event_count=5 if exam_id == 10 else 99,
            tied_attempt_count=1 if exam_id == 10 else 2,
            tied_attempt_ids=(991,) if exam_id == 10 else (881, 882),
        )

    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(
                    status,
                    (1 if status is AttemptStatus.SUBMITTED else 0)
                    if exam_id == 10
                    else (2 if status is AttemptStatus.CANCELLED else 0),
                )
                for status in AttemptStatus
            ),
        ),
    )
    monkeypatch.setattr(orchestrator, "load_exam_score_statistics", scoped_scores)
    monkeypatch.setattr(orchestrator, "load_highest_event_count_report", scoped_events)

    prepared = run(db, message, exam_id=10)
    payload = prepared.reporting_input.root.model_dump(mode="json")
    assert payload["category"] == category

    if category == "attempt_counts_by_status":
        counts = {
            row["status"]: row["count"]
            for row in payload["result"]["data"]["status_counts"]
        }
        assert counts[selected_value[0]] == selected_value[1]
        assert counts[other_exam_value[0]] == 0
    elif category == "exam_score_statistics":
        assert payload["result"]["data"][selected_value[0]] == selected_value[1]
        assert payload["result"]["data"][selected_value[0]] != other_exam_value[1]
    elif category == "attempts_with_highest_event_count":
        assert payload["result"]["data"][selected_value[0]] == selected_value[1]
        assert payload["result"]["data"][selected_value[0]] != other_exam_value[1]
    assert "881" not in str(payload)
    assert "882" not in str(payload)


def test_unsupported_and_ambiguous_are_controlled_without_report_payload(db, monkeypatch):
    loader = Mock(side_effect=AssertionError("unsupported query must not load data"))
    monkeypatch.setattr(orchestrator, "load_attempt_status_counts", loader)
    monkeypatch.setattr(orchestrator, "load_exam_score_statistics", loader)
    monkeypatch.setattr(orchestrator, "load_highest_event_count_report", loader)

    unsupported = run(db, "سلام")
    ambiguous = run(db, "میانگین نمره آزمون و ضبط ناقص")

    assert unsupported.classification.outcome.value == "unsupported"
    assert unsupported.controlled_message == orchestrator.UNSUPPORTED_QUERY_MESSAGE
    assert unsupported.reporting_input is None
    assert ambiguous.classification.outcome.value == "ambiguous"
    assert ambiguous.controlled_message == orchestrator.UNSUPPORTED_QUERY_MESSAGE
    assert ambiguous.reporting_input is None
    loader.assert_not_called()


def test_unknown_exam_is_rejected_before_classification_or_data_load(db, monkeypatch):
    classifier = Mock(side_effect=AssertionError("must check exam first"))
    loader = Mock(side_effect=AssertionError("must check exam first"))
    monkeypatch.setattr(orchestrator, "classify_hr_query", classifier)
    monkeypatch.setattr(orchestrator, "load_attempt_status_counts", loader)

    with pytest.raises(orchestrator.HRReportingExamNotFoundError):
        run(db, "تعداد تلاش‌ها به تفکیک وضعیت", exam_id=404)

    classifier.assert_not_called()
    loader.assert_not_called()


def test_other_role_is_rejected(db):
    with pytest.raises(orchestrator.HRReportingAccessDeniedError):
        run(db, "سلام", role="TechnicalSupport")


@pytest.mark.parametrize("role", list(HRRole))
def test_each_approved_hr_role_is_accepted(db, monkeypatch, role):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(AttemptStatusCount(status, 0) for status in AttemptStatus),
        ),
    )

    result = run(db, "تعداد تلاش‌ها به تفکیک وضعیت", role=role)

    assert result.reporting_input.root.category == "attempt_counts_by_status"


def test_empty_exam_data_maps_to_empty_contract_states(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(AttemptStatusCount(status, 0) for status in AttemptStatus),
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_exam_score_statistics",
        lambda _db, exam_id: ExamScoreStatistics(
            state="empty", eligible_finalized_score_count=0
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_highest_event_count_report",
        lambda _db, *, exam_id: HighestEventCountReport(state="empty"),
    )

    status_result = run(db, "تعداد تلاش‌ها به تفکیک وضعیت").reporting_input.root.result
    recording_result = run(db, "ضبط ناقص")
    score_result = run(db, "میانگین نمره آزمون").reporting_input.root.result
    event_result = run(db, "بیشترین تعداد رخداد").reporting_input.root.result

    assert status_result.state == "available"
    assert sum(row.count for row in status_result.data.status_counts) == 0
    assert recording_result.reporting_input is None
    assert recording_result.controlled_message == orchestrator.RECORDING_REPORT_BLOCKED_MESSAGE
    assert score_result.state == "empty"
    assert event_result.state == "empty"


def test_payload_contains_aggregates_only_and_omits_personal_data(db, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db, *, exam_id: AttemptStatusCounts(
            state="available",
            status_counts=tuple(AttemptStatusCount(status, 0) for status in AttemptStatus),
        ),
    )

    prepared = run(db, "تعداد تلاش‌ها به تفکیک وضعیت")
    payload = prepared.reporting_input.root.model_dump(mode="json")
    serialized = str(payload)

    assert "CandidatePrivate" not in serialized
    assert "NamePrivate" not in serialized
    assert "private@example.test" not in serialized
    assert "+491234567" not in serialized
    assert "991" not in serialized
    assert "881" not in serialized


def test_nonpositive_or_boolean_exam_id_and_blank_message_are_rejected(db):
    for invalid_id in (0, -1, True, "10"):
        with pytest.raises(orchestrator.HRReportingExamNotFoundError):
            run(db, "سلام", exam_id=invalid_id)
    with pytest.raises(ValueError):
        run(db, "  \t\n")
