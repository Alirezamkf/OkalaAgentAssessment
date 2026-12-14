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

from app.models.assessment_attempt import AttemptStatus  # noqa: E402
from app.models.attempt_event import AttemptEventType  # noqa: E402
from app.services.exam_attempt_listing import (  # noqa: E402
    AttemptListingItem,
    ExamAttemptListingNotFoundError,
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
    "active_session_id_hash VARCHAR(64), previous_session_id_hash VARCHAR(64), session_generation INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE attempt_events ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, "
    "duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}')",
    # Restricted tables exist so a test can prove they are never read.
    "CREATE TABLE exam_questions (id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL)",
    "CREATE TABLE exam_question_options (id INTEGER PRIMARY KEY, is_correct BOOLEAN)",
    "CREATE TABLE candidate_answers (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL)",
    "CREATE TABLE recording_metadata ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "storage_reference VARCHAR(500))",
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
    for restricted in (
        "exam_questions",
        "exam_question_options",
        "candidate_answers",
        "recording_metadata",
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
    # One exam probe, one attempt/candidate join, one event read.
    assert len(statements) == 3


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
