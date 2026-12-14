"""Tests for PRD-based recording completeness reporting (Issue #48)."""

import os

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus
from app.models.recording_metadata import RecordingStatus
from app.services.recording_completeness_report import (
    AVAILABLE_STATE,
    EMPTY_STATE,
    RecordingCompletenessReport,
    UnknownRecordingReportValueError,
    build_recording_completeness_query,
    load_recording_completeness_report,
)


class Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class FakeDB:
    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def execute(self, query):
        self.calls += 1
        return Result(self.rows)


def test_no_terminal_attempts_is_empty():
    result = load_recording_completeness_report(FakeDB([]))
    assert result.state == EMPTY_STATE
    assert result.as_payload() == {"state": "empty"}


def test_complete_requires_both_webcam_and_screen_completed():
    db = FakeDB([
        (1, "webcam", RecordingStatus.COMPLETED),
        (1, "screen", RecordingStatus.COMPLETED),
    ])
    result = load_recording_completeness_report(db)
    assert result.state == AVAILABLE_STATE
    assert result.complete_count == 1
    assert result.no_recording_count == 0
    assert result.incomplete_count == 0


def test_no_recording_is_not_collapsed_into_incomplete():
    result = load_recording_completeness_report(FakeDB([(7, None, None)]))
    assert result.no_recording_count == 1
    assert result.incomplete_count == 0


@pytest.mark.parametrize(
    "rows",
    [
        [(1, "webcam", RecordingStatus.COMPLETED)],
        [(1, "webcam", RecordingStatus.COMPLETED), (1, "screen", RecordingStatus.FAILED)],
        [(1, "webcam", RecordingStatus.INTERRUPTED), (1, "screen", RecordingStatus.COMPLETED)],
        [(1, "webcam", RecordingStatus.RECORDING), (1, "screen", RecordingStatus.COMPLETED)],
    ],
)
def test_partial_failed_interrupted_or_unfinished_sources_are_incomplete(rows):
    result = load_recording_completeness_report(FakeDB(rows))
    assert result.incomplete_count == 1
    assert result.incomplete_attempt_ids == (1,)


def test_three_recording_states_are_counted_separately():
    result = load_recording_completeness_report(FakeDB([
        (1, "webcam", RecordingStatus.COMPLETED),
        (1, "screen", RecordingStatus.COMPLETED),
        (2, None, None),
        (3, "webcam", RecordingStatus.COMPLETED),
    ]))
    assert result.complete_count == 1
    assert result.no_recording_count == 1
    assert result.incomplete_count == 1
    assert result.as_payload()["data"]["recording_counts"] == [
        {"status": "Complete", "count": 1},
        {"status": "No Recording", "count": 1},
        {"status": "Incomplete", "count": 1},
    ]


def test_agent_payload_never_contains_attempt_identifiers():
    result = load_recording_completeness_report(FakeDB([
        (8102, "webcam", RecordingStatus.FAILED),
    ]))
    assert result.incomplete_attempt_ids == (8102,)
    assert "8102" not in repr(result.as_payload())
    assert "attempt_id" not in repr(result.as_payload())


def test_query_reads_only_attempt_id_and_recording_source_status():
    query = build_recording_completeness_query()
    selected = [str(column) for column in query.selected_columns]
    assert selected == [
        "assessment_attempts.id",
        "recording_metadata.source",
        "recording_metadata.status",
    ]
    rendered = str(query)
    assert "assessment_attempts.status IN" in rendered


def test_unknown_source_is_rejected_not_silently_ignored():
    with pytest.raises(UnknownRecordingReportValueError):
        load_recording_completeness_report(FakeDB([(1, "microphone", RecordingStatus.COMPLETED)]))


def test_unknown_recording_status_is_rejected():
    with pytest.raises(UnknownRecordingReportValueError):
        load_recording_completeness_report(FakeDB([(1, "webcam", "Corrupted")]))


def test_duplicate_source_is_rejected():
    with pytest.raises(UnknownRecordingReportValueError):
        load_recording_completeness_report(FakeDB([
            (1, "webcam", RecordingStatus.COMPLETED),
            (1, "webcam", RecordingStatus.COMPLETED),
        ]))


def test_pending_metadata_on_non_terminal_attempt_is_not_included_in_result():
    # The SQL query filters terminal attempt statuses; the loader never treats
    # an in-progress capture as an incomplete final recording.
    rendered = str(build_recording_completeness_query())
    assert "assessment_attempts.status IN" in rendered


def test_result_invariants_reject_mismatched_ids():
    with pytest.raises(ValueError):
        RecordingCompletenessReport(
            state=AVAILABLE_STATE,
            incomplete_count=1,
            incomplete_attempt_ids=(),
        )


def test_report_is_read_only_and_executes_one_query():
    db = FakeDB([])
    load_recording_completeness_report(db)
    assert db.calls == 1
