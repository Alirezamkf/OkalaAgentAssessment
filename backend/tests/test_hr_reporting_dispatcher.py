"""Unit tests for deterministic AI-FR-04 report dispatch (Issue #49)."""

import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import pytest

from app.domain.reporting_category import ReportingCategory
from app.services import hr_reporting_dispatcher as dispatcher


def test_status_count_dispatch_invokes_only_its_calculator_and_keeps_envelope(monkeypatch):
    calls = []
    report = SimpleNamespace(
        state="available",
        as_payload=lambda: {"status_counts": [{"status": "Not Started", "count": 2}]},
    )
    monkeypatch.setattr(dispatcher, "load_attempt_status_counts", lambda db: calls.append("status") or report)
    monkeypatch.setattr(dispatcher, "load_exam_score_statistics", lambda *a: pytest.fail("wrong calculator"))
    monkeypatch.setattr(dispatcher, "load_highest_event_count_report", lambda *a, **k: pytest.fail("wrong calculator"))
    monkeypatch.setattr(dispatcher, "load_recording_completeness_report", lambda *a: pytest.fail("wrong calculator"))

    result = dispatcher.dispatch_hr_report(object(), ReportingCategory.ATTEMPT_COUNTS_BY_STATUS)

    assert calls == ["status"]
    assert result.result == {
        "state": "available",
        "data": {"status_counts": [{"status": "Not Started", "count": 2}]},
    }
    assert result.related_attempt_ids == ()


@pytest.mark.parametrize("exam_id", [None, 0, -1, True, "12"])
def test_score_statistics_requires_a_positive_integer_exam_reference(exam_id):
    with pytest.raises(dispatcher.ReportingDispatchError):
        dispatcher.dispatch_hr_report(object(), ReportingCategory.EXAM_SCORE_STATISTICS, exam_id=exam_id)


def test_score_statistics_dispatches_once_with_exam_reference(monkeypatch):
    calls = []
    report = SimpleNamespace(as_payload=lambda: {"state": "empty", "eligible_finalized_score_count": 0})
    monkeypatch.setattr(dispatcher, "load_exam_score_statistics", lambda db, exam_id: calls.append(exam_id) or report)

    result = dispatcher.dispatch_hr_report(object(), ReportingCategory.EXAM_SCORE_STATISTICS, exam_id=27)

    assert calls == [27]
    assert result.result == {"state": "empty", "eligible_finalized_score_count": 0}


def test_highest_event_count_dispatch_uses_unscoped_prd_default_and_keeps_ids_backend_only(monkeypatch):
    calls = []
    report = SimpleNamespace(
        as_payload=lambda: {"state": "available", "data": {
            "maximum_recorded_event_count": 5, "tied_attempt_count": 2
        }},
        tied_attempt_ids=(8, 9),
    )
    monkeypatch.setattr(dispatcher, "load_highest_event_count_report", lambda db, *, exam_id=None: calls.append(exam_id) or report)

    result = dispatcher.dispatch_hr_report(object(), ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT)

    assert calls == [None]
    assert result.result == report.as_payload()
    assert result.related_attempt_ids == (8, 9)
    assert "8" not in repr(result.result)


def test_recording_completeness_dispatch_keeps_incomplete_ids_out_of_agent_payload(monkeypatch):
    report = SimpleNamespace(
        as_payload=lambda: {"state": "available", "data": {
            "recording_counts": [
                {"status": "Complete", "count": 1},
                {"status": "No Recording", "count": 1},
                {"status": "Incomplete", "count": 2},
            ]
        }},
        incomplete_attempt_ids=(21, 22),
    )
    monkeypatch.setattr(dispatcher, "load_recording_completeness_report", lambda db: report)

    result = dispatcher.dispatch_hr_report(object(), ReportingCategory.RECORDING_COMPLETENESS)

    assert result.result == report.as_payload()
    assert result.related_attempt_ids == (21, 22)
    assert "21" not in repr(result.result)


def test_unknown_category_is_rejected_before_any_calculator():
    with pytest.raises(dispatcher.ReportingDispatchError):
        dispatcher.dispatch_hr_report(object(), "not-an-approved-category")


def test_dispatcher_rejects_exam_id_for_non_score_categories(monkeypatch):
    called = []
    monkeypatch.setattr(
        dispatcher, "load_attempt_status_counts",
        lambda db: called.append("status") or SimpleNamespace(
            state="available", as_payload=lambda: {"status_counts": []}
        ),
    )
    with pytest.raises(dispatcher.ReportingDispatchError):
        dispatcher.dispatch_hr_report(
            object(), ReportingCategory.ATTEMPT_COUNTS_BY_STATUS, exam_id=9
        )
    assert called == []


def test_highest_event_count_can_still_be_scoped_when_caller_supplies_exam(monkeypatch):
    calls = []
    report = SimpleNamespace(
        as_payload=lambda: {"state": "empty"},
        tied_attempt_ids=(),
    )
    monkeypatch.setattr(
        dispatcher,
        "load_highest_event_count_report",
        lambda db, *, exam_id=None: calls.append(exam_id) or report,
    )
    dispatcher.dispatch_hr_report(
        object(), ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT, exam_id=44
    )
    assert calls == [44]
