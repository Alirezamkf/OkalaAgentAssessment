"""Tests for global and template-scoped AI-FR-04 report preparation."""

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
from app.models.exam_template import ExamTemplate
from app.services.attempt_status_counts import AttemptStatusCount, AttemptStatusCounts
from app.services import hr_reporting_orchestrator as orchestrator
from app.services.exam_score_statistics import ExamScoreStatistics
from app.services.highest_event_count_report import HighestEventCountReport
from app.services.user_session import AuthenticatedUser


TEMPLATE_DDL = (
    "CREATE TABLE exam_templates (id INTEGER PRIMARY KEY, name TEXT NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME, updated_at DATETIME)"
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(TEMPLATE_DDL)
        connection.exec_driver_sql(
            "INSERT INTO exam_templates VALUES "
            "(10, 'Selected', NULL, 1, '2026-01-01', '2026-01-01'), "
            "(20, 'Other', NULL, 1, '2026-01-01', '2026-01-01')"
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
        exam_template_id=kwargs.pop("exam_template_id", None),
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
        lambda _db: AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(status, 1 if status is AttemptStatus.SUBMITTED else 0)
                for status in AttemptStatus
            ),
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_exam_template_score_statistics",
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
        lambda _db: HighestEventCountReport(
            state="available",
            maximum_recorded_event_count=2,
            tied_attempt_count=1,
            tied_attempt_ids=(991,),
        ),
    )

    prepared = run(
        db,
        message,
        **({"exam_template_id": 10} if category is ReportingCategory.EXAM_SCORE_STATISTICS else {}),
    )

    assert prepared.classification.category is category
    assert isinstance(prepared.reporting_input, NaturalLanguageReportingInput)
    assert prepared.reporting_input.root.category == category.value
    assert prepared.controlled_message is None


def test_status_counts_are_global_and_include_all_states(db, monkeypatch):
    calls = []

    def global_counts(_db):
        calls.append("global")
        return AttemptStatusCounts(
            state="available",
            status_counts=tuple(
                AttemptStatusCount(
                    status,
                    1 if status is AttemptStatus.SUBMITTED else 0,
                )
                for status in AttemptStatus
            ),
        )

    monkeypatch.setattr(orchestrator, "load_attempt_status_counts", global_counts)

    prepared = run(db, "تعداد تلاش‌ها به تفکیک وضعیت")
    payload = prepared.reporting_input.root.model_dump(mode="json")

    assert calls == ["global"]
    assert payload["category"] == "attempt_counts_by_status"
    counts = {row["status"]: row["count"] for row in payload["result"]["data"]["status_counts"]}
    assert counts["Submitted"] == 1
    assert counts["Cancelled"] == 0


def test_score_report_requires_a_template_and_aggregates_that_template(db, monkeypatch):
    loader = Mock(return_value=ExamScoreStatistics(
        state="available",
        eligible_finalized_score_count=2,
        average_score=Decimal("31.00"),
        minimum_score=Decimal("11.00"),
        maximum_score=Decimal("51.00"),
    ))
    monkeypatch.setattr(orchestrator, "load_exam_template_score_statistics", loader)

    missing = run(db, "میانگین نمره آزمون")
    assert missing.requires_exam_template_selection is True
    assert missing.reporting_input is None
    loader.assert_not_called()

    prepared = run(db, "میانگین نمره آزمون", exam_template_id=10)
    payload = prepared.reporting_input.root.model_dump(mode="json")
    assert payload["category"] == "exam_score_statistics"
    assert payload["result"]["data"] == {
        "eligible_finalized_score_count": 2,
        "average_score": "31.00",
        "minimum_score": "11.00",
        "maximum_score": "51.00",
    }
    loader.assert_called_once_with(db, 10)


def test_global_event_report_returns_ties_only_in_backend(db, monkeypatch):
    loader = Mock(return_value=HighestEventCountReport(
        state="available",
        maximum_recorded_event_count=5,
        tied_attempt_count=2,
        tied_attempt_ids=(881, 882),
    ))
    monkeypatch.setattr(orchestrator, "load_highest_event_count_report", loader)

    prepared = run(db, "بیشترین تعداد رخداد")
    payload = prepared.reporting_input.root.model_dump(mode="json")
    assert payload["result"]["data"] == {
        "maximum_recorded_event_count": 5,
        "tied_attempt_count": 2,
    }
    assert prepared.report_attempt_ids == (881, 882)
    assert "881" not in str(payload) and "882" not in str(payload)
    loader.assert_called_once_with(db)


def test_unsupported_and_ambiguous_are_controlled_without_report_payload(db, monkeypatch):
    loader = Mock(side_effect=AssertionError("unsupported query must not load data"))
    monkeypatch.setattr(orchestrator, "load_attempt_status_counts", loader)
    monkeypatch.setattr(orchestrator, "load_exam_template_score_statistics", loader)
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


def test_unknown_template_is_rejected_before_score_data_load(db, monkeypatch):
    loader = Mock(side_effect=AssertionError("must check template first"))
    monkeypatch.setattr(orchestrator, "load_exam_template_score_statistics", loader)

    with pytest.raises(orchestrator.HRReportingExamNotFoundError):
        run(db, "میانگین نمره آزمون", exam_template_id=404)

    loader.assert_not_called()


def test_other_role_is_rejected(db):
    with pytest.raises(orchestrator.HRReportingAccessDeniedError):
        run(db, "سلام", role="TechnicalSupport")


@pytest.mark.parametrize("role", list(HRRole))
def test_each_approved_hr_role_is_accepted(db, monkeypatch, role):
    monkeypatch.setattr(
        orchestrator,
        "load_attempt_status_counts",
        lambda _db: AttemptStatusCounts(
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
        lambda _db: AttemptStatusCounts(
            state="available",
            status_counts=tuple(AttemptStatusCount(status, 0) for status in AttemptStatus),
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_exam_template_score_statistics",
        lambda _db, exam_id: ExamScoreStatistics(
            state="empty", eligible_finalized_score_count=0
        ),
    )
    monkeypatch.setattr(
        orchestrator,
        "load_highest_event_count_report",
        lambda _db: HighestEventCountReport(state="empty"),
    )

    status_result = run(db, "تعداد تلاش‌ها به تفکیک وضعیت").reporting_input.root.result
    recording_result = run(db, "ضبط ناقص")
    score_result = run(
        db, "میانگین نمره آزمون", exam_template_id=10
    ).reporting_input.root.result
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
        lambda _db: AttemptStatusCounts(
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


def test_nonpositive_or_boolean_template_id_and_blank_message_are_rejected(db):
    for invalid_id in (0, -1, True, "10"):
        with pytest.raises(orchestrator.HRReportingExamNotFoundError):
            run(db, "میانگین نمره آزمون", exam_template_id=invalid_id)
    with pytest.raises(ValueError):
        run(db, "  \t\n")
