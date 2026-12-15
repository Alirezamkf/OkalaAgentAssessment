"""SQLite service tests for the read-only HR attempt details service."""

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus, HRDecision  # noqa: E402
from app.models.attempt_event import AttemptEventType  # noqa: E402
from app.models.recording_metadata import RecordingStatus  # noqa: E402
from app.services.exam_attempt_details import (  # noqa: E402
    ExamAttemptDetailsNotFoundError,
    get_assessment_attempt_details,
)

BASE = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    ddl = (
        "CREATE TABLE candidates (id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
        "CREATE TABLE users (id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL)",
        "CREATE TABLE assessment_attempts (id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, status VARCHAR(20) NOT NULL, created_at DATETIME NOT NULL, started_at DATETIME, completed_at DATETIME, official_score NUMERIC(10,2), max_score NUMERIC(10,2), hr_decision VARCHAR(20) NOT NULL, hr_decided_by_id INTEGER, hr_decision_updated_at DATETIME)",
        "CREATE TABLE attempt_events (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, duration_seconds INTEGER, event_metadata JSON NOT NULL DEFAULT '{}')",
        "CREATE TABLE recording_metadata (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, started_at DATETIME, ended_at DATETIME, file_size_bytes BIGINT, media_type VARCHAR(100), storage_reference VARCHAR(1024))",
    )
    with engine.begin() as connection:
        for statement in ddl:
            connection.exec_driver_sql(statement)
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def seed_attempt(db, *, status="Submitted", started_at=BASE, completed_at=BASE + timedelta(minutes=20), score="7.50", decision="Unset", decided_by=None, decision_at=None):
    db.execute(text("INSERT INTO candidates VALUES (1, 'Sara', 'Ahmadi', 'sara@example.test', '555-0100')"))
    if decided_by is not None:
        db.execute(text("INSERT INTO users VALUES (5, 'Reza', 'Karimi')"))
    db.execute(
        text("INSERT INTO assessment_attempts VALUES (11, 100, 1, :status, :created, :started, :completed, :score, 10.00, :decision, :decided_by, :decision_at)"),
        {"status": status, "created": BASE, "started": started_at, "completed": completed_at, "score": score, "decision": decision, "decided_by": decided_by, "decision_at": decision_at},
    )
    db.commit()


def test_details_return_persisted_attempt_recordings_and_chronological_events_without_private_fields(db):
    seed_attempt(db, decision="Accepted", decided_by=5, decision_at=BASE + timedelta(minutes=21))
    db.execute(text("INSERT INTO recording_metadata VALUES (1, 11, 'webcam', 'Completed', :start, :end, 1000, 'video/webm', 'secret-storage-ref')"), {"start": BASE, "end": BASE + timedelta(minutes=20)})
    db.execute(text("INSERT INTO recording_metadata VALUES (2, 11, 'screen', 'Completed', :start, :end, 2000, 'video/webm', 'secret-storage-ref')"), {"start": BASE, "end": BASE + timedelta(minutes=20)})
    db.execute(text("INSERT INTO attempt_events VALUES (2, 11, 'TabVisible', :at, 0, '{}')"), {"at": BASE + timedelta(minutes=2)})
    db.execute(text("INSERT INTO attempt_events VALUES (1, 11, 'TabHidden', :at, 15, '{}')"), {"at": BASE + timedelta(minutes=1)})
    db.execute(text("INSERT INTO attempt_events VALUES (3, 11, 'Idle', :at, NULL, '{}')"), {"at": BASE + timedelta(minutes=3)})
    db.commit()

    result = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)

    assert result.attempt_id == 11
    assert result.exam_id == 100
    assert (result.first_name, result.last_name, result.email, result.phone) == ("Sara", "Ahmadi", "sara@example.test", "555-0100")
    assert result.status is AttemptStatus.SUBMITTED
    assert result.net_duration_seconds == 1200
    assert result.official_score == Decimal("7.50")
    assert result.recording_completeness == "Complete"
    assert [r.source for r in result.recordings] == ["screen", "webcam"]
    assert result.hr_decision is HRDecision.ACCEPTED
    assert result.hr_decided_by.user_id == 5
    assert [e.event_id for e in result.events] == [1, 2, 3]
    assert [e.duration_seconds for e in result.events] == [15, 0, None]
    assert result.event_counts.total_event_count == 3
    assert result.event_counts.tab_hidden_count == 1
    assert result.event_counts.tab_visible_count == 1
    assert result.event_counts.idle_count == 1
    assert "storage_reference" not in repr(result)
    assert "secret-storage-ref" not in repr(result)
    assert "event_metadata" not in repr(result)


def test_details_preserve_missing_optional_values_and_zero_score(db):
    seed_attempt(db, status="In Progress", completed_at=None, score="0.00")
    result = get_assessment_attempt_details(
        db, exam_id=100, attempt_id=11,
        now_fn=lambda: BASE + timedelta(minutes=5),
    )
    assert result.completed_at is None
    assert result.net_duration_seconds == 300
    assert result.official_score == Decimal("0.00")
    assert result.recording_completeness == "None"
    assert result.recordings == ()
    assert result.events == ()
    assert result.event_counts.total_event_count == 0
    assert result.hr_decision is HRDecision.UNSET
    assert result.hr_decided_by is None
    assert result.hr_decision_updated_at is None


@pytest.mark.parametrize("exam_id, attempt_id", [(999, 11), (100, 999)])
def test_unknown_attempt_or_exam_mismatch_is_not_found(db, exam_id, attempt_id):
    seed_attempt(db)
    with pytest.raises(ExamAttemptDetailsNotFoundError):
        get_assessment_attempt_details(db, exam_id=exam_id, attempt_id=attempt_id)


def test_recording_completeness_is_incomplete_when_a_required_source_is_missing(db):
    seed_attempt(db)
    db.execute(text("INSERT INTO recording_metadata (id, attempt_id, source, status) VALUES (1, 11, 'webcam', 'Failed')"))
    db.commit()
    result = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)
    assert result.recording_completeness == "Incomplete"
    assert len(result.recordings) == 1


def test_event_duration_zero_and_null_are_preserved(db):
    seed_attempt(db)
    db.execute(text("INSERT INTO attempt_events VALUES (1, 11, 'TabHidden', :at, 0, '{}')"), {"at": BASE})
    db.execute(text("INSERT INTO attempt_events VALUES (2, 11, 'Idle', :at, NULL, '{}')"), {"at": BASE + timedelta(seconds=1)})
    db.commit()
    result = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)
    assert [event.duration_seconds for event in result.events] == [0, None]


def test_recording_pause_duration_is_measured_from_persisted_events(db):
    seed_attempt(db, started_at=BASE, completed_at=BASE + timedelta(minutes=10))
    db.execute(
        text("INSERT INTO attempt_events VALUES (1, 11, 'CameraStopped', :at, NULL, '{}')"),
        {"at": BASE + timedelta(minutes=2)},
    )
    db.execute(
        text("INSERT INTO attempt_events VALUES (2, 11, 'RecordingGap', :at, 120, '{\"source\": \"webcam\"}')"),
        {"at": BASE + timedelta(minutes=4)},
    )
    db.commit()

    result = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)

    assert result.net_duration_seconds == 480
    assert [event.duration_seconds for event in result.events] == [None, 120]
