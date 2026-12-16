"""Tests for HR attempt export data preparation (Issue #184)."""

from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models.attempt_event import AttemptEventType
from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.services import exam_attempt_export as export
from app.services.exam_attempt_listing import (
    AttemptEventCounts,
    AttemptListingItem,
    DecisionAdministrator,
    RecordingCompleteness,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE attempt_events (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}')"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def listing_item(
    *,
    attempt_id=11,
    status=AttemptStatus.SUBMITTED,
    official_score=Decimal("0.00"),
    completeness=RecordingCompleteness.COMPLETE,
    event_counts=None,
):
    return AttemptListingItem(
        attempt_id=attempt_id,
        candidate_id=21,
        first_name="Sara",
        last_name="Ahmadi",
        email="sara@example.test",
        phone=None,
        status=status,
        started_at=datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc),
        completed_at=datetime(2026, 12, 1, 8, 25, tzinfo=timezone.utc),
        net_duration_seconds=1500,
        official_score=official_score,
        max_score=Decimal("10.00"),
        recording_completeness=completeness,
        event_counts=event_counts or AttemptEventCounts(
            total_event_count=0,
            tab_hidden_count=0,
            tab_visible_count=0,
            copy_attempt_count=0,
            paste_attempt_count=0,
            idle_count=0,
        ),
        hr_decision=HRDecision.UNSET,
        hr_decided_by=None,
        hr_decision_updated_at=None,
    )


def insert_event(db, event_id, event_type, occurred_at, duration):
    db.execute(
        text(
            "INSERT INTO attempt_events "
            "(id, attempt_id, event_type, occurred_at, duration_seconds, event_metadata) "
            "VALUES (:id, 11, :type, :occurred, :duration, :metadata)"
        ),
        {
            "id": event_id,
            "type": event_type,
            "occurred": occurred_at,
            "duration": duration,
            "metadata": '{"private": "must never be exported"}',
        },
    )
    db.commit()


def test_export_includes_all_listing_fields_and_preserves_zero_score(db, monkeypatch):
    admin = DecisionAdministrator(user_id=7, first_name="HR", last_name="Admin")
    item = listing_item(official_score=Decimal("0.00"))
    item = AttemptListingItem(
        **{**item.__dict__, "hr_decision": HRDecision.ACCEPTED,
           "hr_decided_by": admin,
           "hr_decision_updated_at": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)}
    )
    monkeypatch.setattr(export, "list_exam_attempts", lambda *args, **kwargs: [item])

    result = export.prepare_exam_attempt_export(db, exam_id=100)

    row = result.attempts[0]
    assert result.exam_id == 100
    assert row.official_score == Decimal("0.00")
    assert row.max_score == Decimal("10.00")
    assert row.hr_decision is HRDecision.ACCEPTED
    assert row.hr_decided_by == admin
    assert row.recording_completeness is RecordingCompleteness.COMPLETE
    assert row.events == ()
    assert row.started_at.isoformat() == "2026-12-01T11:30:00+03:30"
    assert row.completed_at.isoformat() == "2026-12-01T11:55:00+03:30"
    assert row.hr_decision_updated_at.isoformat() == "2026-12-01T12:30:00+03:30"


def test_missing_optional_values_remain_null_and_recording_none_stays_distinct(db, monkeypatch):
    item = listing_item(official_score=None, completeness=RecordingCompleteness.NONE)
    item = AttemptListingItem(
        **{**item.__dict__, "started_at": None, "completed_at": None,
           "net_duration_seconds": None, "max_score": None}
    )
    monkeypatch.setattr(export, "list_exam_attempts", lambda *args, **kwargs: [item])

    row = export.prepare_exam_attempt_export(db, exam_id=100).attempts[0]

    assert row.official_score is None
    assert row.max_score is None
    assert row.started_at is None
    assert row.completed_at is None
    assert row.net_duration_seconds is None
    assert row.recording_completeness is RecordingCompleteness.NONE


def test_all_supported_filters_are_delegated_to_existing_listing(db, monkeypatch):
    captured = {}

    def listing(db_arg, **kwargs):
        captured.update(db=db_arg, **kwargs)
        return []

    monkeypatch.setattr(export, "list_exam_attempts", listing)

    result = export.prepare_exam_attempt_export(
        db,
        exam_id=42,
        status="Submitted",
        recording_completeness="Incomplete",
        hr_decision="Needs Review",
    )

    assert result.attempts == ()
    assert captured == {
        "db": db,
        "exam_id": 42,
        "status": "Submitted",
        "recording_completeness": "Incomplete",
        "hr_decision": "Needs Review",
    }


def test_empty_listing_does_not_read_event_rows(db, monkeypatch):
    monkeypatch.setattr(export, "list_exam_attempts", lambda *args, **kwargs: [])
    result = export.prepare_exam_attempt_export(db, exam_id=100)
    assert result.attempts == ()


def test_per_event_details_keep_types_order_timestamps_and_duration_values(db, monkeypatch):
    counts = AttemptEventCounts(
        total_event_count=4,
        tab_hidden_count=1,
        tab_visible_count=1,
        copy_attempt_count=0,
        paste_attempt_count=0,
        idle_count=0,
    )
    monkeypatch.setattr(
        export,
        "list_exam_attempts",
        lambda *args, **kwargs: [listing_item(event_counts=counts)],
    )
    insert_event(db, 1, "TabHidden", "2026-12-01 08:01:00", 12)
    insert_event(db, 2, "TabVisible", "2026-12-01 08:02:00", 0)
    insert_event(db, 3, "RecordingGap", "2026-12-01 08:03:00", None)
    insert_event(db, 4, "Idle", "2026-12-01 08:04:00", 30)

    row = export.prepare_exam_attempt_export(db, exam_id=100).attempts[0]

    assert row.total_event_count == 4
    assert row.tab_hidden_count == 1
    assert row.tab_visible_count == 1
    assert row.copy_attempt_count == 0
    assert row.paste_attempt_count == 0
    assert row.idle_count == 0
    assert [event.event_type for event in row.events] == [
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.TAB_VISIBLE,
        AttemptEventType.RECORDING_GAP,
        AttemptEventType.IDLE,
    ]
    assert [event.duration_seconds for event in row.events] == [12, 0, None, 30]
    assert [event.event_id for event in row.events] == [1, 2, 3, 4]
    assert row.events[0].occurred_at.isoformat() == "2026-12-01T11:31:00+03:30"
    assert "private" not in repr(row.events)


def test_event_details_are_scoped_to_exported_attempts_only(db, monkeypatch):
    monkeypatch.setattr(
        export,
        "list_exam_attempts",
        lambda *args, **kwargs: [listing_item(attempt_id=11)],
    )
    db.execute(
        text(
            "INSERT INTO attempt_events (id, attempt_id, event_type, occurred_at, duration_seconds) "
            "VALUES (1, 11, 'TabHidden', '2026-12-01 08:01:00', 1), "
            "(2, 99, 'TabVisible', '2026-12-01 08:02:00', 2)"
        )
    )
    db.commit()

    events = export.prepare_exam_attempt_export(db, exam_id=100).attempts[0].events
    assert [event.event_type for event in events] == [AttemptEventType.TAB_HIDDEN]
    assert [event.event_id for event in events] == [1]


def test_naive_database_event_timestamps_are_treated_as_utc(db, monkeypatch):
    monkeypatch.setattr(export, "list_exam_attempts", lambda *args, **kwargs: [listing_item()])
    insert_event(db, 1, "TabHidden", "2026-12-01 08:00:00", None)

    event_item = export.prepare_exam_attempt_export(db, exam_id=100).attempts[0].events[0]

    assert event_item.occurred_at.isoformat() == "2026-12-01T11:30:00+03:30"


def test_invalid_event_duration_fails_closed(db, monkeypatch):
    monkeypatch.setattr(export, "list_exam_attempts", lambda *args, **kwargs: [listing_item()])
    insert_event(db, 1, "TabHidden", "2026-12-01 08:00:00", -1)
    with pytest.raises(ValueError, match="invalid duration"):
        export.prepare_exam_attempt_export(db, exam_id=100)

