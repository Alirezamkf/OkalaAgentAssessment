"""Service-level tests for the Issue #158 HR exam attempt listing.

The suite mirrors the ORM constraints in SQLite DDL, the way
``test_exam_candidate_listing`` and ``test_exam_cancellation`` do, so the tests
prove the service's behaviour without a database server. Every test asserts on
persisted state and on the SQL the service actually issued.
"""

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, event, text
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
from app.services.exam_attempt_listing import (  # noqa: E402
    AttemptEventCounts,
    AttemptListingItem,
    DecisionAdministrator,
    ExamAttemptListingNotFoundError,
    RecordingCompleteness,
    list_exam_attempts,
)

DDL = (
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, available_until DATETIME NOT NULL)",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Not Started', "
    "created_at DATETIME NOT NULL, started_at DATETIME, completed_at DATETIME, "
    "deadline_at DATETIME, current_question_position INTEGER, "
    "official_score NUMERIC(10, 2), max_score NUMERIC(10, 2), "
    "hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', hr_decided_by_id INTEGER, "
    "hr_decision_updated_at DATETIME, "
    "active_session_id_hash VARCHAR(64))",
    "CREATE TABLE attempt_events ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, "
    "duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}')",
    # Restricted tables exist so a test can prove they are never read.
    "CREATE TABLE exam_questions (id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL)",
    "CREATE TABLE exam_question_options (id INTEGER PRIMARY KEY, is_correct BOOLEAN)",
    "CREATE TABLE candidate_answers (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL)",
    # ``recording_metadata`` is read by the Issue #163 classification, but only
    # its ``attempt_id``, ``source``, and ``status`` columns. ``storage_reference``
    # stays on the table so a test can prove it is never selected.
    "CREATE TABLE recording_metadata ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, "
    "started_at DATETIME, ended_at DATETIME, file_size_bytes BIGINT, "
    "media_type VARCHAR(100), storage_reference VARCHAR(500))",
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), role VARCHAR(32), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, "
    "profile_image_reference VARCHAR(500))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY, candidate_id INTEGER NOT NULL, exam_id INTEGER NOT NULL, "
    "token_hash VARCHAR(64) NOT NULL)",
)

BASE = datetime(2026, 3, 1, 9, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def seed_exam(db, *, exam_id=100, status="Published"):
    db.execute(
        text(
            "INSERT INTO exams (id, name, status, duration_minutes, "
            "available_from, available_until) "
            "VALUES (:id, :name, :status, 25, :start, :end)"
        ),
        {
            "id": exam_id,
            "name": f"Exam {exam_id}",
            "status": status,
            "start": "2026-03-01 09:00:00",
            "end": "2026-03-02 09:00:00",
        },
    )


def seed_candidate(db, *, candidate_id, first_name="Sara", last_name="Ahmadi",
                   email=None, phone=None):
    db.execute(
        text(
            "INSERT INTO candidates (id, first_name, last_name, email, phone) "
            "VALUES (:id, :first_name, :last_name, :email, :phone)"
        ),
        {
            "id": candidate_id,
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
        },
    )


def seed_attempt(
    db,
    *,
    attempt_id,
    candidate_id,
    exam_id=100,
    status=AttemptStatus.SUBMITTED,
    started_at=None,
    completed_at=None,
    official_score=None,
    max_score=None,
):
    db.execute(
        text(
            "INSERT INTO assessment_attempts (id, exam_id, candidate_id, "
            "exam_invitation_id, status, created_at, started_at, completed_at, "
            "official_score, max_score) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status, "
            ":created_at, :started_at, :completed_at, :official_score, :max_score)"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "invitation_id": attempt_id,
            "status": status.value if isinstance(status, AttemptStatus) else status,
            "created_at": "2026-03-01 08:00:00",
            "started_at": _stamp(started_at),
            "completed_at": _stamp(completed_at),
            "official_score": _numeric(official_score),
            "max_score": _numeric(max_score),
        },
    )


def seed_event(db, *, attempt_id, event_type, occurred_at, source=None, event_id=None):
    metadata = "{}" if source is None else '{"source": "%s"}' % source
    db.execute(
        text(
            "INSERT INTO attempt_events (id, attempt_id, event_type, occurred_at, "
            "event_metadata) VALUES (:id, :attempt_id, :event_type, :occurred_at, "
            ":event_metadata)"
        ),
        {
            "id": event_id,
            "attempt_id": attempt_id,
            "event_type": event_type.value,
            "occurred_at": _stamp(occurred_at),
            "event_metadata": metadata,
        },
    )


def _numeric(value):
    """Bind a Decimal to SQLite, which has no native decimal type."""

    return None if value is None else float(value)


def _stamp(value):
    if value is None:
        return None
    return value.strftime("%Y-%m-%d %H:%M:%S")


def at(minutes=0, seconds=0):
    return BASE + timedelta(minutes=minutes, seconds=seconds)


def seed_recording(db, *, attempt_id, source, status, recording_id=None,
                   storage_reference=None):
    """Persist one recording-metadata row for an attempt and source."""

    db.execute(
        text(
            "INSERT INTO recording_metadata (id, attempt_id, source, status, "
            "storage_reference) VALUES (:id, :attempt_id, :source, :status, "
            ":storage_reference)"
        ),
        {
            "id": recording_id,
            "attempt_id": attempt_id,
            "source": source,
            "status": status.value if isinstance(status, RecordingStatus) else status,
            "storage_reference": storage_reference,
        },
    )


def seed_administrator(db, *, user_id, first_name="Reza", last_name="Karimi"):
    """Persist one staff account, the way ``users`` stores it."""

    db.execute(
        text(
            "INSERT INTO users (id, username, password_hash, first_name, "
            "last_name, position, role) VALUES (:id, :username, :password_hash, "
            ":first_name, :last_name, :position, :role)"
        ),
        {
            "id": user_id,
            "username": f"hr{user_id}",
            "password_hash": "not-a-real-hash",
            "first_name": first_name,
            "last_name": last_name,
            "position": "HR Specialist",
            "role": "HR",
        },
    )


def seed_decision(db, *, attempt_id, decision, decided_by_id=None,
                  updated_at=None):
    """Persist the three HR-decision columns the way FR-30 stores them."""

    db.execute(
        text(
            "UPDATE assessment_attempts SET hr_decision = :decision, "
            "hr_decided_by_id = :decided_by_id, "
            "hr_decision_updated_at = :updated_at WHERE id = :attempt_id"
        ),
        {
            "attempt_id": attempt_id,
            "decision": decision.value if isinstance(decision, HRDecision) else decision,
            "decided_by_id": decided_by_id,
            "updated_at": _stamp(updated_at),
        },
    )


def only_item(db, **kwargs):
    """The single listing row, asserting there is exactly one."""

    result = list_exam_attempts(db, exam_id=100, **kwargs)
    assert len(result) == 1
    return result[0]


# --------------------------------------------------------------------------
# Exam scoping
# --------------------------------------------------------------------------


def test_returns_only_attempts_of_the_requested_exam(db):
    seed_exam(db, exam_id=100)
    seed_exam(db, exam_id=200)
    seed_candidate(db, candidate_id=1)
    seed_candidate(db, candidate_id=2)
    seed_attempt(db, attempt_id=11, candidate_id=1, exam_id=100)
    seed_attempt(db, attempt_id=12, candidate_id=2, exam_id=200)
    db.commit()

    result = list_exam_attempts(db, exam_id=100)

    assert [item.attempt_id for item in result] == [11]


def test_a_candidate_shared_across_exams_appears_only_through_this_exams_attempt(db):
    seed_exam(db, exam_id=100)
    seed_exam(db, exam_id=200)
    seed_candidate(db, candidate_id=7, first_name="Shared", last_name="Person")
    seed_attempt(db, attempt_id=21, candidate_id=7, exam_id=100)
    seed_attempt(db, attempt_id=22, candidate_id=7, exam_id=200)
    db.commit()

    result = list_exam_attempts(db, exam_id=200)

    assert [item.attempt_id for item in result] == [22]
    assert result[0].candidate_id == 7


def test_an_exam_without_attempts_returns_an_empty_list(db):
    seed_exam(db, exam_id=100)
    db.commit()

    assert list_exam_attempts(db, exam_id=100) == []


def test_a_missing_exam_raises_not_found(db):
    with pytest.raises(ExamAttemptListingNotFoundError):
        list_exam_attempts(db, exam_id=999)


def test_a_missing_exam_is_reported_even_when_other_exams_have_attempts(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, exam_id=100)
    db.commit()

    with pytest.raises(ExamAttemptListingNotFoundError):
        list_exam_attempts(db, exam_id=101)


def test_results_are_ordered_by_attempt_id(db):
    seed_exam(db, exam_id=100)
    for candidate_id in (3, 1, 2):
        seed_candidate(db, candidate_id=candidate_id)
    seed_attempt(db, attempt_id=33, candidate_id=3)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_attempt(db, attempt_id=22, candidate_id=2)
    db.commit()

    assert [item.attempt_id for item in list_exam_attempts(db, exam_id=100)] == [
        11,
        22,
        33,
    ]


# --------------------------------------------------------------------------
# Cancelled exams stay retrievable
# --------------------------------------------------------------------------


def test_a_cancelled_exam_and_its_attempts_remain_retrievable(db):
    seed_exam(db, exam_id=100, status="Cancelled")
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        status=AttemptStatus.CANCELLED,
        started_at=at(),
        completed_at=at(minutes=5),
    )
    db.commit()

    result = list_exam_attempts(db, exam_id=100)

    assert len(result) == 1
    assert result[0].status is AttemptStatus.CANCELLED


def test_a_created_exam_is_listed_the_same_way_as_a_published_one(db):
    seed_exam(db, exam_id=100, status="Created")
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.NOT_STARTED)
    db.commit()

    assert len(list_exam_attempts(db, exam_id=100)) == 1


# --------------------------------------------------------------------------
# All six statuses, and filtering
# --------------------------------------------------------------------------


def test_all_six_attempt_statuses_are_representable(db):
    seed_exam(db, exam_id=100)
    for index, status in enumerate(AttemptStatus, start=1):
        seed_candidate(db, candidate_id=index)
        seed_attempt(db, attempt_id=index, candidate_id=index, status=status)
    db.commit()

    result = list_exam_attempts(db, exam_id=100)

    assert [item.status for item in result] == list(AttemptStatus)
    assert len({item.status for item in result}) == 6


@pytest.mark.parametrize("status", list(AttemptStatus))
def test_filtering_returns_only_the_matching_status(db, status):
    seed_exam(db, exam_id=100)
    for index, each in enumerate(AttemptStatus, start=1):
        seed_candidate(db, candidate_id=index)
        seed_attempt(db, attempt_id=index, candidate_id=index, status=each)
    db.commit()

    result = list_exam_attempts(db, exam_id=100, status=status)

    assert [item.status for item in result] == [status]


def test_filtering_by_a_status_with_no_attempts_returns_empty(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.SUBMITTED)
    db.commit()

    assert list_exam_attempts(db, exam_id=100, status=AttemptStatus.IN_PROGRESS) == []


def test_filtering_accepts_the_persisted_status_value(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.TIMED_OUT)
    db.commit()

    result = list_exam_attempts(db, exam_id=100, status="Timed Out")

    assert [item.attempt_id for item in result] == [11]


def test_an_unknown_status_filter_is_rejected(db):
    seed_exam(db, exam_id=100)
    db.commit()

    with pytest.raises(ValueError):
        list_exam_attempts(db, exam_id=100, status="Abandoned")


# --------------------------------------------------------------------------
# Scores: persisted only, NULL distinct from zero
# --------------------------------------------------------------------------


def test_scores_are_returned_exactly_as_persisted(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        official_score=Decimal("7.50"),
        max_score=Decimal("10.00"),
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.official_score == Decimal("7.50")
    assert item.max_score == Decimal("10.00")


def test_a_zero_score_is_preserved_and_is_not_null(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        official_score=Decimal("0.00"),
        max_score=Decimal("10.00"),
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.official_score is not None
    assert item.official_score == Decimal("0.00")


def test_an_attempt_without_a_score_stays_null_and_is_distinguishable_from_zero(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_candidate(db, candidate_id=2)
    seed_attempt(db, attempt_id=11, candidate_id=1, official_score=None)
    seed_attempt(db, attempt_id=12, candidate_id=2, official_score=Decimal("0.00"))
    db.commit()

    unscored, scored_zero = list_exam_attempts(db, exam_id=100)

    assert unscored.official_score is None
    assert scored_zero.official_score == Decimal("0.00")
    assert unscored.official_score != scored_zero.official_score


def test_max_score_is_returned_even_when_no_official_score_exists(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        status=AttemptStatus.IN_PROGRESS,
        official_score=None,
        max_score=Decimal("12.00"),
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.official_score is None
    assert item.max_score == Decimal("12.00")


def test_listing_never_writes_a_score(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        official_score=Decimal("4.00"),
        max_score=Decimal("10.00"),
    )
    db.commit()

    list_exam_attempts(db, exam_id=100)

    stored = db.execute(
        text("SELECT official_score, max_score FROM assessment_attempts WHERE id = 11")
    ).one()
    assert stored[0] == Decimal("4.00")
    assert stored[1] == Decimal("10.00")


def test_listing_does_not_fill_a_null_score(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, official_score=None)
    db.commit()

    list_exam_attempts(db, exam_id=100)

    stored = db.execute(
        text("SELECT official_score FROM assessment_attempts WHERE id = 11")
    ).scalar_one()
    assert stored is None


# --------------------------------------------------------------------------
# Timestamps
# --------------------------------------------------------------------------


def test_start_and_end_timestamps_are_returned_as_utc(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=30),
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.started_at == at()
    assert item.completed_at == at(minutes=30)
    assert item.started_at.tzinfo is not None
    assert item.completed_at.tzinfo is not None


def test_a_not_started_attempt_has_no_timestamps_and_no_duration(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.NOT_STARTED)
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.started_at is None
    assert item.completed_at is None
    assert item.net_duration_seconds is None


# --------------------------------------------------------------------------
# Net duration
# --------------------------------------------------------------------------


def test_net_duration_of_a_finished_attempt_is_the_elapsed_span(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=20),
    )
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 1200


def test_net_duration_excludes_a_closed_recording_pause(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=20),
    )
    seed_event(
        db,
        attempt_id=11,
        event_id=1,
        event_type=AttemptEventType.CAMERA_STOPPED,
        occurred_at=at(minutes=5),
    )
    seed_event(
        db,
        attempt_id=11,
        event_id=2,
        event_type=AttemptEventType.RECORDING_GAP,
        occurred_at=at(minutes=5, seconds=90),
        source="webcam",
    )
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 1110


def test_net_duration_subtracts_overlapping_webcam_and_screen_pauses_once(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=20),
    )
    # Webcam down 5:00-6:00, screen down 5:30-6:30. The union is 90 seconds,
    # not the 120 seconds the two spans add up to.
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=5))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.SCREEN_SHARE_STOPPED, occurred_at=at(minutes=5, seconds=30))
    seed_event(db, attempt_id=11, event_id=3,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=6), source="webcam")
    seed_event(db, attempt_id=11, event_id=4,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=6, seconds=30), source="screen")
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 1110


def test_net_duration_ignores_internet_outages(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=20),
    )
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.NETWORK_DISCONNECTED, occurred_at=at(minutes=5))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.NETWORK_RESTORED, occurred_at=at(minutes=10))
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 1200


def test_net_duration_of_a_running_attempt_uses_the_supplied_clock(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        status=AttemptStatus.IN_PROGRESS,
        started_at=at(),
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100, now_fn=lambda: at(minutes=7))[0]

    assert item.net_duration_seconds == 420


def test_an_open_pause_is_closed_at_the_attempt_end_not_at_the_read(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=10),
    )
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=8))
    db.commit()

    # The pause never closed, so it is clipped at completed_at: 2 minutes are
    # removed, not the 52 minutes between the pause and this read.
    item = list_exam_attempts(db, exam_id=100, now_fn=lambda: at(minutes=60))[0]

    assert item.net_duration_seconds == 480


def test_a_pause_that_covers_the_whole_attempt_floors_at_zero(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(),
        completed_at=at(minutes=2),
    )
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at())
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=2), source="webcam")
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 0


def test_a_terminal_attempt_without_completed_at_reports_no_duration(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        status=AttemptStatus.INTERRUPTED,
        started_at=at(),
        completed_at=None,
    )
    db.commit()

    item = list_exam_attempts(db, exam_id=100, now_fn=lambda: at(minutes=30))[0]

    assert item.started_at == at()
    assert item.net_duration_seconds is None


def test_a_backwards_persisted_span_reports_no_duration(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        started_at=at(minutes=10),
        completed_at=at(minutes=5),
    )
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds is None


def test_a_pause_belonging_to_another_attempt_is_not_subtracted(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_candidate(db, candidate_id=2)
    seed_attempt(db, attempt_id=11, candidate_id=1, started_at=at(), completed_at=at(minutes=20))
    seed_attempt(db, attempt_id=12, candidate_id=2, started_at=at(), completed_at=at(minutes=20))
    seed_event(db, attempt_id=12, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=5))
    seed_event(db, attempt_id=12, event_id=2,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=6), source="webcam")
    db.commit()

    durations = {
        item.attempt_id: item.net_duration_seconds
        for item in list_exam_attempts(db, exam_id=100)
    }

    assert durations == {11: 1200, 12: 1140}


def test_a_gap_event_without_a_recognised_source_leaves_the_pause_open(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, started_at=at(), completed_at=at(minutes=20))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=5))
    # A RecordingGap with no ``source`` key cannot be attributed to webcam or
    # screen, so it is skipped exactly as ``recording_interruption`` skips it.
    # The webcam pause therefore stays open and is clipped at the attempt end.
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=6))
    db.commit()

    assert list_exam_attempts(db, exam_id=100)[0].net_duration_seconds == 300


# --------------------------------------------------------------------------
# The payload contract
# --------------------------------------------------------------------------


def test_the_row_carries_exactly_the_permitted_fields(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert set(item.__dataclass_fields__) == {
        "attempt_id",
        "candidate_id",
        "first_name",
        "last_name",
        "email",
        "phone",
        "status",
        "started_at",
        "completed_at",
        "net_duration_seconds",
        "official_score",
        "max_score",
        # Issue #163 additions.
        "recording_completeness",
        "event_counts",
        "hr_decision",
        "hr_decided_by",
        "hr_decision_updated_at",
    }
    assert isinstance(item, AttemptListingItem)


def test_candidate_identity_is_returned_for_hr(db):
    seed_exam(db, exam_id=100)
    seed_candidate(
        db,
        candidate_id=1,
        first_name="Sara",
        last_name="Ahmadi",
        email="sara@example.test",
        phone="+989120000001",
    )
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert (item.first_name, item.last_name) == ("Sara", "Ahmadi")
    assert item.email == "sara@example.test"
    assert item.phone == "+989120000001"


def test_a_candidate_without_contact_details_reports_none(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1, email=None, phone=None)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    item = list_exam_attempts(db, exam_id=100)[0]

    assert item.email is None
    assert item.phone is None


# --------------------------------------------------------------------------
# Read-only behaviour and query shape
# --------------------------------------------------------------------------


def test_listing_issues_no_write_and_never_commits(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, started_at=at(), completed_at=at(minutes=5))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=1))
    db.commit()

    statements, writes, flushes, commits = [], [], [], []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
        if statement.lstrip().split(None, 1)[0].lower() != "select":
            writes.append(statement)

    @event.listens_for(db, "before_flush")
    def capture_flush(session, flush_context, instances):
        flushes.append(True)

    @event.listens_for(db, "before_commit")
    def capture_commit(session):
        commits.append(True)

    list_exam_attempts(db, exam_id=100)

    assert writes == []
    assert flushes == []
    assert commits == []


def test_listing_never_reads_restricted_tables(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    list_exam_attempts(db, exam_id=100)

    read = " ".join(statements)
    assert "assessment_attempts" in read
    assert "candidates" in read
    # Issue #163 reads recording metadata for its completeness classification, so
    # the table is no longer off limits -- but only three of its columns are.
    assert "recording_metadata" in read
    assert "recording_metadata.storage_reference" not in read
    assert "recording_metadata.media_type" not in read
    assert "recording_metadata.file_size_bytes" not in read
    for restricted in (
        "exam_questions",
        "exam_question_options",
        "candidate_answers",
        "exam_invitations",
    ):
        assert restricted not in read


def test_listing_uses_a_constant_number_of_queries_regardless_of_attempt_count(db):
    seed_exam(db, exam_id=100)
    for candidate_id in range(1, 6):
        seed_candidate(db, candidate_id=candidate_id)
        seed_attempt(
            db,
            attempt_id=candidate_id,
            candidate_id=candidate_id,
            started_at=at(),
            completed_at=at(minutes=10),
        )
        seed_event(db, attempt_id=candidate_id, event_id=candidate_id,
                   event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=1))
    db.commit()

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    result = list_exam_attempts(db, exam_id=100)

    assert len(result) == 5
    # One exam probe, one attempt/candidate/administrator projection, one
    # recording-metadata read, one grouped event-count read, one pause read.
    assert len(statements) == 5


def test_listing_does_not_materialize_orm_entities(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    list_exam_attempts(db, exam_id=100)

    assert not any(
        isinstance(obj, object) and obj.__class__.__module__.startswith("app.models")
        for obj in db.identity_map.values()
    )


def test_listing_does_not_mutate_persisted_attempt_state(db):
    seed_exam(db, exam_id=100)
    seed_candidate(db, candidate_id=1)
    seed_attempt(
        db,
        attempt_id=11,
        candidate_id=1,
        status=AttemptStatus.IN_PROGRESS,
        started_at=at(),
        official_score=None,
    )
    db.commit()

    before = db.execute(
        text("SELECT status, started_at, completed_at, official_score FROM assessment_attempts WHERE id = 11")
    ).one()

    list_exam_attempts(db, exam_id=100, now_fn=lambda: at(minutes=5))

    after = db.execute(
        text("SELECT status, started_at, completed_at, official_score FROM assessment_attempts WHERE id = 11")
    ).one()
    assert before == after


# --------------------------------------------------------------------------
# Issue #163: recording completeness (FR-28)
# --------------------------------------------------------------------------


def test_both_sources_completed_is_complete(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=2, attempt_id=11, source="screen",
                   status=RecordingStatus.COMPLETED)
    db.commit()

    assert only_item(db).recording_completeness is RecordingCompleteness.COMPLETE


def test_one_missing_source_is_incomplete(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED)
    db.commit()

    assert only_item(db).recording_completeness is RecordingCompleteness.INCOMPLETE


def test_no_recording_metadata_is_none_and_not_incomplete(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.NOT_STARTED)
    db.commit()

    item = only_item(db)

    assert item.recording_completeness is RecordingCompleteness.NONE
    assert item.recording_completeness is not RecordingCompleteness.INCOMPLETE


@pytest.mark.parametrize(
    "status",
    [
        RecordingStatus.PENDING,
        RecordingStatus.STARTING,
        RecordingStatus.RECORDING,
        RecordingStatus.INTERRUPTED,
        RecordingStatus.FAILED,
    ],
)
def test_a_non_completed_source_is_never_complete(db, status):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=2, attempt_id=11, source="screen", status=status)
    db.commit()

    assert only_item(db).recording_completeness is RecordingCompleteness.INCOMPLETE


def test_initialized_metadata_missing_a_required_source_is_incomplete(db):
    # Only the screen row exists: the webcam source was never initialized, which
    # is a missing required source even though the metadata is not absent.
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="screen",
                   status=RecordingStatus.COMPLETED)
    db.commit()

    assert only_item(db).recording_completeness is RecordingCompleteness.INCOMPLETE


def test_both_sources_present_but_both_failed_is_incomplete(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.FAILED)
    seed_recording(db, recording_id=2, attempt_id=11, source="screen",
                   status=RecordingStatus.FAILED)
    db.commit()

    assert only_item(db).recording_completeness is RecordingCompleteness.INCOMPLETE


def test_listing_never_writes_recording_metadata(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.FAILED)
    db.commit()

    before = db.execute(
        text("SELECT attempt_id, source, status FROM recording_metadata ORDER BY id")
    ).all()

    list_exam_attempts(db, exam_id=100)

    after = db.execute(
        text("SELECT attempt_id, source, status FROM recording_metadata ORDER BY id")
    ).all()
    assert before == after
    assert len(after) == 1


def test_a_recording_of_another_attempt_does_not_classify_this_one(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_candidate(db, candidate_id=2)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_attempt(db, attempt_id=12, candidate_id=2)
    seed_recording(db, recording_id=1, attempt_id=12, source="webcam",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=2, attempt_id=12, source="screen",
                   status=RecordingStatus.COMPLETED)
    db.commit()

    by_id = {item.attempt_id: item for item in list_exam_attempts(db, exam_id=100)}

    assert by_id[11].recording_completeness is RecordingCompleteness.NONE
    assert by_id[12].recording_completeness is RecordingCompleteness.COMPLETE


# --------------------------------------------------------------------------
# Issue #163: event counts
# --------------------------------------------------------------------------


def test_an_attempt_with_no_events_reports_zero_for_every_count(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    counts = only_item(db).event_counts

    assert counts == AttemptEventCounts(
        total_event_count=0,
        tab_hidden_count=0,
        tab_visible_count=0,
        copy_attempt_count=0,
        paste_attempt_count=0,
        idle_count=0,
    )


def test_mixed_event_types_are_counted_separately(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    events = [
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.TAB_HIDDEN,
        AttemptEventType.TAB_VISIBLE,
        AttemptEventType.COPY_ATTEMPT,
        AttemptEventType.PASTE_ATTEMPT,
        AttemptEventType.PASTE_ATTEMPT,
        AttemptEventType.PASTE_ATTEMPT,
        AttemptEventType.IDLE,
    ]
    for index, event_type in enumerate(events, start=1):
        seed_event(db, attempt_id=11, event_id=index, event_type=event_type,
                   occurred_at=at(seconds=index))
    db.commit()

    counts = only_item(db).event_counts

    assert counts.total_event_count == 8
    assert counts.tab_hidden_count == 2
    assert counts.tab_visible_count == 1
    assert counts.copy_attempt_count == 1
    assert counts.paste_attempt_count == 3
    assert counts.idle_count == 1


def test_the_total_counts_every_event_type_not_only_the_five(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    events = [
        AttemptEventType.REENTERED,
        AttemptEventType.CAMERA_STOPPED,
        AttemptEventType.SCREEN_SHARE_STOPPED,
        AttemptEventType.CONCURRENT_SESSION_BLOCKED,
        AttemptEventType.NETWORK_DISCONNECTED,
        AttemptEventType.NETWORK_RESTORED,
        AttemptEventType.RECORDING_GAP,
        AttemptEventType.IDLE,
    ]
    for index, event_type in enumerate(events, start=1):
        seed_event(db, attempt_id=11, event_id=index, event_type=event_type,
                   occurred_at=at(seconds=index))
    db.commit()

    counts = only_item(db).event_counts

    assert counts.total_event_count == 8
    assert counts.idle_count == 1
    assert counts.tab_hidden_count == 0
    assert counts.tab_visible_count == 0
    assert counts.copy_attempt_count == 0
    assert counts.paste_attempt_count == 0


def test_tab_visible_is_not_counted_as_reentered(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.TAB_VISIBLE, occurred_at=at(seconds=1))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.REENTERED, occurred_at=at(seconds=2))
    db.commit()

    counts = only_item(db).event_counts

    # One of each, and neither is folded into the other.
    assert counts.tab_visible_count == 1
    assert counts.total_event_count == 2


def test_a_repeated_event_type_is_counted_once_per_row(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    for index in range(1, 6):
        seed_event(db, attempt_id=11, event_id=index,
                   event_type=AttemptEventType.COPY_ATTEMPT,
                   occurred_at=at(seconds=index))
    db.commit()

    counts = only_item(db).event_counts

    assert counts.copy_attempt_count == 5
    assert counts.total_event_count == 5


def test_event_counts_are_isolated_per_attempt(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_candidate(db, candidate_id=2)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_attempt(db, attempt_id=12, candidate_id=2)
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.IDLE, occurred_at=at(seconds=1))
    for index in range(2, 6):
        seed_event(db, attempt_id=12, event_id=index,
                   event_type=AttemptEventType.TAB_HIDDEN,
                   occurred_at=at(seconds=index))
    db.commit()

    by_id = {item.attempt_id: item for item in list_exam_attempts(db, exam_id=100)}

    assert by_id[11].event_counts.total_event_count == 1
    assert by_id[11].event_counts.idle_count == 1
    assert by_id[11].event_counts.tab_hidden_count == 0
    assert by_id[12].event_counts.total_event_count == 4
    assert by_id[12].event_counts.tab_hidden_count == 4
    assert by_id[12].event_counts.idle_count == 0


def test_event_counts_are_non_negative_integers(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.TAB_HIDDEN, occurred_at=at(seconds=1))
    db.commit()

    counts = only_item(db).event_counts

    for name in (
        "total_event_count",
        "tab_hidden_count",
        "tab_visible_count",
        "copy_attempt_count",
        "paste_attempt_count",
        "idle_count",
    ):
        value = getattr(counts, name)
        assert isinstance(value, int) and not isinstance(value, bool)
        assert value >= 0


def test_event_counts_do_not_change_the_net_duration(db):
    # The pause calculation and the event tally read the same log, and adding the
    # tally must not disturb the duration.
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1,
                 started_at=at(), completed_at=at(minutes=20))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=5))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.RECORDING_GAP,
               occurred_at=at(minutes=5, seconds=90), source="webcam")
    seed_event(db, attempt_id=11, event_id=3,
               event_type=AttemptEventType.TAB_HIDDEN, occurred_at=at(minutes=7))
    db.commit()

    item = only_item(db)

    assert item.net_duration_seconds == 1110
    assert item.event_counts.total_event_count == 3
    assert item.event_counts.tab_hidden_count == 1


# --------------------------------------------------------------------------
# Issue #163: HR decision, administrator, and timestamp (FR-29, FR-30)
# --------------------------------------------------------------------------


def test_an_undecided_attempt_reports_unset_with_no_administrator(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    db.commit()

    item = only_item(db)

    assert item.hr_decision is HRDecision.UNSET
    assert item.hr_decided_by is None
    assert item.hr_decision_updated_at is None


@pytest.mark.parametrize(
    "decision",
    [HRDecision.ACCEPTED, HRDecision.REJECTED, HRDecision.NEEDS_REVIEW],
)
def test_the_latest_decision_and_its_administrator_are_returned(db, decision):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_administrator(db, user_id=5, first_name="Reza", last_name="Karimi")
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_decision(db, attempt_id=11, decision=decision, decided_by_id=5,
                  updated_at=at(minutes=40))
    db.commit()

    item = only_item(db)

    assert item.hr_decision is decision
    assert item.hr_decided_by == DecisionAdministrator(
        user_id=5, first_name="Reza", last_name="Karimi"
    )
    assert item.hr_decision_updated_at == at(minutes=40)
    assert item.hr_decision_updated_at.tzinfo is not None


def test_the_administrator_carries_only_the_approved_identity_fields(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_administrator(db, user_id=5)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_decision(db, attempt_id=11, decision=HRDecision.ACCEPTED, decided_by_id=5,
                  updated_at=at(minutes=40))
    db.commit()

    administrator = only_item(db).hr_decided_by

    assert set(administrator.__dataclass_fields__) == {
        "user_id",
        "first_name",
        "last_name",
    }


def test_the_listing_never_selects_an_account_secret(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_administrator(db, user_id=5)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_decision(db, attempt_id=11, decision=HRDecision.ACCEPTED, decided_by_id=5,
                  updated_at=at(minutes=40))
    db.commit()

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    list_exam_attempts(db, exam_id=100)

    read = " ".join(statements)
    assert "users" in read
    for secret in (
        "password_hash",
        "username",
        "user_sessions",
        "profile_image_reference",
        "is_system_account",
    ):
        assert secret not in read


def test_a_decision_is_never_inferred_from_the_score_or_the_events(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1,
                 official_score=Decimal("0.00"), max_score=Decimal("10.00"))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.TAB_HIDDEN, occurred_at=at(seconds=1))
    db.commit()

    item = only_item(db)

    assert item.hr_decision is HRDecision.UNSET
    assert item.hr_decided_by is None
    assert item.hr_decision_updated_at is None


def test_listing_never_writes_a_decision(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_administrator(db, user_id=5)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_decision(db, attempt_id=11, decision=HRDecision.REJECTED, decided_by_id=5,
                  updated_at=at(minutes=40))
    db.commit()

    before = db.execute(
        text(
            "SELECT hr_decision, hr_decided_by_id, hr_decision_updated_at "
            "FROM assessment_attempts WHERE id = 11"
        )
    ).one()

    list_exam_attempts(db, exam_id=100)

    after = db.execute(
        text(
            "SELECT hr_decision, hr_decided_by_id, hr_decision_updated_at "
            "FROM assessment_attempts WHERE id = 11"
        )
    ).one()
    assert before == after


# --------------------------------------------------------------------------
# Issue #163: the three filters (FR-27)
# --------------------------------------------------------------------------


def seed_filter_world(db):
    """Three attempts: complete+accepted, incomplete+unset, none+rejected."""

    seed_exam(db)
    seed_administrator(db, user_id=5)
    for candidate_id in (1, 2, 3):
        seed_candidate(db, candidate_id=candidate_id)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.SUBMITTED)
    seed_attempt(db, attempt_id=12, candidate_id=2, status=AttemptStatus.TIMED_OUT)
    seed_attempt(db, attempt_id=13, candidate_id=3, status=AttemptStatus.INTERRUPTED)

    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=2, attempt_id=11, source="screen",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=3, attempt_id=12, source="webcam",
                   status=RecordingStatus.COMPLETED)
    # Attempt 13 has no recording metadata at all.

    seed_decision(db, attempt_id=11, decision=HRDecision.ACCEPTED, decided_by_id=5,
                  updated_at=at(minutes=40))
    seed_decision(db, attempt_id=13, decision=HRDecision.REJECTED, decided_by_id=5,
                  updated_at=at(minutes=41))
    db.commit()


@pytest.mark.parametrize(
    "completeness, expected",
    [
        (RecordingCompleteness.COMPLETE, [11]),
        (RecordingCompleteness.INCOMPLETE, [12]),
        (RecordingCompleteness.NONE, [13]),
    ],
)
def test_filtering_by_recording_completeness(db, completeness, expected):
    seed_filter_world(db)

    result = list_exam_attempts(db, exam_id=100, recording_completeness=completeness)

    assert [item.attempt_id for item in result] == expected
    assert {item.recording_completeness for item in result} == {completeness}


@pytest.mark.parametrize(
    "decision, expected",
    [
        (HRDecision.ACCEPTED, [11]),
        (HRDecision.REJECTED, [13]),
        (HRDecision.NEEDS_REVIEW, []),
        (HRDecision.UNSET, [12]),
    ],
)
def test_filtering_by_hr_decision_including_unset(db, decision, expected):
    seed_filter_world(db)

    result = list_exam_attempts(db, exam_id=100, hr_decision=decision)

    assert [item.attempt_id for item in result] == expected


def test_the_three_filters_compose(db):
    seed_filter_world(db)

    result = list_exam_attempts(
        db,
        exam_id=100,
        status=AttemptStatus.SUBMITTED,
        recording_completeness=RecordingCompleteness.COMPLETE,
        hr_decision=HRDecision.ACCEPTED,
    )

    assert [item.attempt_id for item in result] == [11]


def test_a_combination_with_no_match_is_empty(db):
    seed_filter_world(db)

    result = list_exam_attempts(
        db,
        exam_id=100,
        status=AttemptStatus.INTERRUPTED,
        recording_completeness=RecordingCompleteness.COMPLETE,
    )

    assert result == []


def test_filters_accept_the_persisted_values(db):
    seed_filter_world(db)

    result = list_exam_attempts(
        db,
        exam_id=100,
        status="Submitted",
        recording_completeness="Complete",
        hr_decision="Accepted",
    )

    assert [item.attempt_id for item in result] == [11]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"recording_completeness": "Partial"},
        {"hr_decision": "Passed"},
        {"status": "Abandoned"},
    ],
)
def test_an_unsupported_filter_value_is_rejected(db, kwargs):
    seed_exam(db)
    db.commit()

    with pytest.raises(ValueError):
        list_exam_attempts(db, exam_id=100, **kwargs)


def test_filtering_by_recording_completeness_reads_no_extra_queries(db):
    seed_filter_world(db)

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    list_exam_attempts(db, exam_id=100,
                       recording_completeness=RecordingCompleteness.COMPLETE)

    assert len(statements) == 5


# --------------------------------------------------------------------------
# Issue #163: existing behaviour is unchanged
# --------------------------------------------------------------------------


def test_scores_and_duration_are_unchanged_by_the_new_fields(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1,
                 started_at=at(), completed_at=at(minutes=20),
                 official_score=Decimal("7.50"), max_score=Decimal("10.00"))
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED)
    seed_recording(db, recording_id=2, attempt_id=11, source="screen",
                   status=RecordingStatus.COMPLETED)
    db.commit()

    item = only_item(db)

    assert item.official_score == Decimal("7.50")
    assert item.max_score == Decimal("10.00")
    assert item.net_duration_seconds == 1200
    assert item.started_at == at()
    assert item.completed_at == at(minutes=20)
    assert item.recording_completeness is RecordingCompleteness.COMPLETE


def test_a_null_score_stays_null_with_recording_and_events_present(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, official_score=None)
    seed_recording(db, recording_id=1, attempt_id=11, source="webcam",
                   status=RecordingStatus.FAILED)
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.IDLE, occurred_at=at(seconds=1))
    db.commit()

    item = only_item(db)

    assert item.official_score is None
    assert item.recording_completeness is RecordingCompleteness.INCOMPLETE
    assert item.event_counts.idle_count == 1


def test_the_query_count_stays_bounded_as_attempts_grow(db):
    seed_exam(db)
    seed_administrator(db, user_id=5)
    for candidate_id in range(1, 11):
        seed_candidate(db, candidate_id=candidate_id)
        seed_attempt(db, attempt_id=candidate_id, candidate_id=candidate_id,
                     started_at=at(), completed_at=at(minutes=10))
        seed_recording(db, recording_id=candidate_id, attempt_id=candidate_id,
                       source="webcam", status=RecordingStatus.COMPLETED)
        seed_event(db, attempt_id=candidate_id, event_id=candidate_id,
                   event_type=AttemptEventType.TAB_HIDDEN, occurred_at=at(minutes=1))
        seed_decision(db, attempt_id=candidate_id, decision=HRDecision.ACCEPTED,
                      decided_by_id=5, updated_at=at(minutes=11))
    db.commit()

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    result = list_exam_attempts(db, exam_id=100)

    assert len(result) == 10
    # Still five statements for ten attempts: no per-attempt query.
    assert len(statements) == 5


def test_an_empty_listing_issues_no_follow_up_queries(db):
    seed_exam(db)
    db.commit()

    statements = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    assert list_exam_attempts(db, exam_id=100) == []
    # Only the exam probe and the (empty) projection.
    assert len(statements) == 2


def test_listing_with_the_new_fields_issues_no_write(db):
    seed_filter_world(db)

    statements, writes, flushes, commits = [], [], [], []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
        if statement.lstrip().split(None, 1)[0].lower() != "select":
            writes.append(statement)

    @event.listens_for(db, "before_flush")
    def capture_flush(session, flush_context, instances):
        flushes.append(True)

    @event.listens_for(db, "before_commit")
    def capture_commit(session):
        commits.append(True)

    list_exam_attempts(db, exam_id=100)

    assert writes == []
    assert flushes == []
    assert commits == []


# --------------------------------------------------------------------------
# Issue #170: HR assessment attempt details service
# --------------------------------------------------------------------------


def test_details_returns_attempt_recordings_events_and_latest_decision(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1, first_name="Sara", last_name="Ahmadi",
                   email="sara@example.test", phone="555-0100")
    seed_administrator(db, user_id=5)
    seed_attempt(
        db, attempt_id=11, candidate_id=1, status=AttemptStatus.SUBMITTED,
        started_at=at(), completed_at=at(minutes=20),
        official_score=Decimal("7.50"), max_score=Decimal("10.00"),
    )
    seed_recording(db, attempt_id=11, source="webcam",
                   status=RecordingStatus.COMPLETED, recording_id=1,
                   storage_reference="private-webcam-ref")
    seed_recording(db, attempt_id=11, source="screen",
                   status=RecordingStatus.COMPLETED, recording_id=2,
                   storage_reference="private-screen-ref")
    seed_decision(db, attempt_id=11, decision=HRDecision.ACCEPTED,
                  decided_by_id=5, updated_at=at(minutes=21))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.TAB_HIDDEN, occurred_at=at(minutes=2))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.IDLE, occurred_at=at(minutes=3))
    db.execute(
        text("UPDATE attempt_events SET duration_seconds=0 WHERE id=1")
    )
    db.execute(
        text("UPDATE attempt_events SET duration_seconds=17 WHERE id=2")
    )
    db.commit()

    details = get_assessment_attempt_details(
        db, exam_id=100, attempt_id=11, now_fn=lambda: at(minutes=22)
    )

    assert details.attempt_id == 11
    assert details.exam_id == 100
    assert details.first_name == "Sara"
    assert details.email == "sara@example.test"
    assert details.status is AttemptStatus.SUBMITTED
    assert details.net_duration_seconds == 1200
    assert details.official_score == Decimal("7.50")
    assert details.recording_completeness == "Complete"
    assert [item.source for item in details.recordings] == ["screen", "webcam"]
    assert details.event_counts.total_event_count == 2
    assert details.event_counts.tab_hidden_count == 1
    assert details.event_counts.idle_count == 1
    assert [item.event_id for item in details.events] == [1, 2]
    assert [item.duration_seconds for item in details.events] == [0, 17]
    assert details.hr_decision is HRDecision.ACCEPTED
    assert details.hr_decided_by == DecisionAdministrator(
        user_id=5, first_name="Reza", last_name="Karimi"
    )
    assert details.hr_decision_updated_at == at(minutes=21)


def test_details_scope_attempt_to_requested_exam_and_hide_unknown_ids(db):
    seed_exam(db, exam_id=100)
    seed_exam(db, exam_id=200)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, exam_id=200)
    db.commit()

    with pytest.raises(ExamAttemptDetailsNotFoundError):
        get_assessment_attempt_details(db, exam_id=100, attempt_id=11)

    with pytest.raises(ExamAttemptDetailsNotFoundError):
        get_assessment_attempt_details(db, exam_id=100, attempt_id=999)


def test_details_preserve_missing_optional_values_and_zero_vs_null_durations(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1, status=AttemptStatus.IN_PROGRESS,
                 started_at=at())
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.TAB_VISIBLE, occurred_at=at(seconds=1))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.COPY_ATTEMPT, occurred_at=at(seconds=2))
    db.execute(text("UPDATE attempt_events SET duration_seconds=0 WHERE id=1"))
    db.commit()

    details = get_assessment_attempt_details(
        db, exam_id=100, attempt_id=11, now_fn=lambda: at(minutes=2)
    )

    assert details.started_at == at()
    assert details.completed_at is None
    assert details.official_score is None
    assert details.max_score is None
    assert details.recording_completeness == "None"
    assert details.recordings == ()
    assert details.hr_decision is HRDecision.UNSET
    assert details.hr_decided_by is None
    assert details.hr_decision_updated_at is None
    assert [event.duration_seconds for event in details.events] == [0, None]
    assert details.event_counts.tab_visible_count == 1
    assert details.event_counts.copy_attempt_count == 1


def test_details_reports_incomplete_recording_and_does_not_expose_storage_or_event_metadata(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1)
    seed_recording(db, attempt_id=11, source="webcam",
                   status=RecordingStatus.FAILED, recording_id=1,
                   storage_reference="secret-storage-location")
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.REENTERED, occurred_at=at(seconds=1))
    db.commit()

    details = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)

    assert details.recording_completeness == "Incomplete"
    assert len(details.recordings) == 1
    assert not hasattr(details.recordings[0], "storage_reference")
    assert not hasattr(details.events[0], "event_metadata")
    assert details.event_counts.total_event_count == 1
    assert details.event_counts.tab_hidden_count == 0


def test_details_returns_events_in_chronological_order_with_measured_duration(db):
    seed_exam(db)
    seed_candidate(db, candidate_id=1)
    seed_attempt(db, attempt_id=11, candidate_id=1,
                 started_at=at(), completed_at=at(minutes=10))
    seed_event(db, attempt_id=11, event_id=2,
               event_type=AttemptEventType.IDLE, occurred_at=at(minutes=2))
    seed_event(db, attempt_id=11, event_id=1,
               event_type=AttemptEventType.CAMERA_STOPPED, occurred_at=at(minutes=1))
    seed_event(db, attempt_id=11, event_id=3,
               event_type=AttemptEventType.RECORDING_GAP, occurred_at=at(minutes=3),
               source="webcam")
    db.execute(text("UPDATE attempt_events SET duration_seconds=60 WHERE id=2"))
    db.commit()

    details = get_assessment_attempt_details(db, exam_id=100, attempt_id=11)

    assert [item.event_id for item in details.events] == [1, 2, 3]
    assert [item.duration_seconds for item in details.events] == [None, 60, None]
    assert details.net_duration_seconds == 480
