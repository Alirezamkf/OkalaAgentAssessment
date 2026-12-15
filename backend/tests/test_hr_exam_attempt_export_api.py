"""Endpoint and workbook tests for the HR attempt Excel export API."""

from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal
from io import BytesIO
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.v1 import hr_exam_attempt_export as export_api
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.models.attempt_event import AttemptEventType
from app.schemas.exam_attempt_listing import RecordingCompleteness
from app.services.exam_attempt_export import (
    ExamAttemptExportData,
    ExportAttemptItem,
    ExportEventDetail,
)
from app.services.exam_attempt_listing import (
    DecisionAdministrator,
    ExamAttemptListingNotFoundError,
)


URL = "/api/v1/hr/exams/{exam_id}/attempts/export"
TEHRAN = ZoneInfo("Asia/Tehran")


def export_item(**overrides):
    values = dict(
        attempt_id=11,
        candidate_id=21,
        first_name="Sara",
        last_name="Ahmadi",
        email="sara@example.test",
        phone=None,
        status=AttemptStatus.SUBMITTED,
        started_at=datetime(2026, 12, 1, 8, 0, tzinfo=TEHRAN),
        completed_at=datetime(2026, 12, 1, 8, 25, tzinfo=TEHRAN),
        net_duration_seconds=1500,
        official_score=Decimal("0.00"),
        max_score=Decimal("10.00"),
        recording_completeness=RecordingCompleteness.COMPLETE,
        total_event_count=2,
        tab_hidden_count=1,
        tab_visible_count=1,
        copy_attempt_count=0,
        paste_attempt_count=0,
        idle_count=0,
        hr_decision=HRDecision.ACCEPTED,
        hr_decided_by=DecisionAdministrator(
            user_id=7, first_name="HR", last_name="Admin"
        ),
        hr_decision_updated_at=datetime(2026, 12, 1, 9, 0, tzinfo=TEHRAN),
        events=(
            ExportEventDetail(
                event_type=AttemptEventType.TAB_HIDDEN,
                occurred_at=datetime(2026, 12, 1, 8, 1, tzinfo=TEHRAN),
                duration_seconds=0,
            ),
            ExportEventDetail(
                event_type=AttemptEventType.TAB_VISIBLE,
                occurred_at=datetime(2026, 12, 1, 8, 2, tzinfo=TEHRAN),
                duration_seconds=None,
            ),
        ),
    )
    values.update(overrides)
    return ExportAttemptItem(**values)


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    app.include_router(export_api.router)
    app.dependency_overrides[get_authenticated_hr] = lambda: SimpleNamespace(
        hr_user=SimpleNamespace(id=1), role="HR"
    )
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(rollback=lambda: None)
    monkeypatch.setattr(
        export_api,
        "prepare_exam_attempt_export",
        lambda db, **kwargs: ExamAttemptExportData(
            exam_id=kwargs["exam_id"], attempts=(export_item(),)
        ),
    )
    with TestClient(app) as test_client:
        yield test_client


def test_download_returns_valid_workbook_with_all_attempt_and_event_fields(client):
    response = client.get(URL.format(exam_id=100))

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(export_api.EXCEL_CONTENT_TYPE)
    assert response.headers["content-disposition"] == (
        'attachment; filename="assessment-attempts-exam-100.xlsx"'
    )
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"

    workbook = load_workbook(BytesIO(response.content), data_only=True)
    attempts = workbook["Attempts"]
    events = workbook["Events"]
    headers = [cell.value for cell in attempts[1]]
    row = dict(zip(headers, [cell.value for cell in attempts[2]]))

    assert row["Official Score"] == 0
    assert row["Maximum Score"] == 10
    assert row["Total Event Count"] == 2
    assert row["TabHidden Count"] == 1
    assert row["TabVisible Count"] == 1
    assert row["CopyAttempt Count"] == 0
    assert row["PasteAttempt Count"] == 0
    assert row["Idle Count"] == 0
    assert row["HR Decision"] == "Accepted"
    assert row["HR Decided By User ID"] == 7
    assert row["Started At (Asia/Tehran)"] == datetime(2026, 12, 1, 8, 0)

    assert [events.cell(row=n, column=2).value for n in (2, 3)] == [
        "TabHidden",
        "TabVisible",
    ]
    assert events.cell(row=2, column=4).value == 0
    assert events.cell(row=3, column=4).value is None


def test_export_passes_all_filters_to_the_existing_data_service(client, monkeypatch):
    calls = []

    def prepare(db, **kwargs):
        calls.append(kwargs)
        return ExamAttemptExportData(exam_id=100, attempts=())

    monkeypatch.setattr(export_api, "prepare_exam_attempt_export", prepare)
    response = client.get(
        URL.format(exam_id=100),
        params={
            "status": "Submitted",
            "recording_completeness": "Incomplete",
            "hr_decision": "Needs Review",
        },
    )

    assert response.status_code == 200
    assert calls == [
        {
            "exam_id": 100,
            "status": AttemptStatus.SUBMITTED,
            "recording_completeness": RecordingCompleteness.INCOMPLETE,
            "hr_decision": HRDecision.NEEDS_REVIEW,
        }
    ]


def test_empty_result_is_a_valid_workbook_with_headers_only(client, monkeypatch):
    monkeypatch.setattr(
        export_api,
        "prepare_exam_attempt_export",
        lambda db, **kwargs: ExamAttemptExportData(exam_id=100, attempts=()),
    )
    response = client.get(URL.format(exam_id=100))

    assert response.status_code == 200
    workbook = load_workbook(BytesIO(response.content), data_only=True)
    assert workbook["Attempts"].max_row == 1
    assert workbook["Events"].max_row == 1
    assert workbook["Attempts"].cell(row=1, column=1).value == "Attempt ID"


def test_zero_and_missing_scores_are_distinct(client, monkeypatch):
    item = export_item(official_score=None, max_score=None)
    monkeypatch.setattr(
        export_api,
        "prepare_exam_attempt_export",
        lambda db, **kwargs: ExamAttemptExportData(exam_id=100, attempts=(item,)),
    )
    response = client.get(URL.format(exam_id=100))
    workbook = load_workbook(BytesIO(response.content), data_only=True)
    headers = [cell.value for cell in workbook["Attempts"][1]]
    values = [cell.value for cell in workbook["Attempts"][2]]
    row = dict(zip(headers, values))
    assert row["Official Score"] is None
    assert row["Maximum Score"] is None


def test_unknown_exam_returns_safe_not_found(client, monkeypatch):
    def missing(*args, **kwargs):
        raise ExamAttemptListingNotFoundError("private exam lookup detail")

    monkeypatch.setattr(export_api, "prepare_exam_attempt_export", missing)
    response = client.get(URL.format(exam_id=404))
    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}
    assert "private exam lookup detail" not in response.text


def test_database_failure_returns_safe_error(client, monkeypatch):
    def fail(*args, **kwargs):
        raise SQLAlchemyError("private database details")

    monkeypatch.setattr(export_api, "prepare_exam_attempt_export", fail)
    response = client.get(URL.format(exam_id=100))
    assert response.status_code == 500
    assert response.json() == {"detail": "Exam attempts could not be exported"}
    assert "private database details" not in response.text


@pytest.mark.parametrize(
    ("exam_id", "params"),
    [
        ("0", {}),
        ("-1", {}),
        ("not-an-id", {}),
        ("100", {"status": "Unknown"}),
        ("100", {"recording_completeness": "Unknown"}),
        ("100", {"hr_decision": "Unknown"}),
    ],
)
def test_invalid_exam_or_filter_is_rejected(client, exam_id, params):
    response = client.get(URL.format(exam_id=exam_id), params=params)
    assert response.status_code == 422


def test_unauthenticated_request_is_rejected_before_export_service(client, monkeypatch):
    from app.api.dependencies.hr_auth import get_authenticated_hr

    calls = []
    monkeypatch.setattr(
        export_api,
        "prepare_exam_attempt_export",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    client.app.dependency_overrides.pop(get_authenticated_hr, None)

    response = client.get(URL.format(exam_id=100))

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}
    assert calls == []


def test_spreadsheet_text_is_written_as_literal_not_formula():
    workbook_bytes = export_api._build_workbook(
        (export_item(first_name="=HYPERLINK(\"https://example.test\")"),)
    )
    workbook = load_workbook(BytesIO(workbook_bytes), data_only=False)
    cell = workbook["Attempts"].cell(row=2, column=3)
    assert cell.value == '=HYPERLINK("https://example.test")'
    assert cell.data_type == "s"
