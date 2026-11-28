"""Issue #190 focused tests for retention eligibility evaluation."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AssessmentRetentionProcessing,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
    RetentionProcessingStatus,
)
from app.services import retention_eligibility as eligibility

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


@pytest.fixture
def db():
    """Isolated in-memory SQLite DB with FK enforcement; no production DB."""

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import AttemptEvent, ExamQuestionOption

    column = AttemptEvent.__table__.c.event_metadata
    original_default = column.server_default
    option_index = next(
        (index for index in ExamQuestionOption.__table__.indexes
         if index.name == "uq_exam_question_options_one_correct"),
        None,
    )
    column.server_default = None
    if option_index is not None:
        ExamQuestionOption.__table__.indexes.discard(option_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        column.server_default = original_default
        if option_index is not None:
            ExamQuestionOption.__table__.indexes.add(option_index)

    with Session(engine) as session:
        yield session
    engine.dispose()


def make_hr(db: Session) -> HRUser:
    user = HRUser(
        id=1, username="hr", password_hash="hash",
        first_name="Test", last_name="HR", position="Recruiter",
    )
    db.add(user)
    db.flush()
    return user


def make_exam(
    db: Session,
    hr: HRUser,
    *,
    exam_id: int,
    available_until: datetime | None,
    available_from: datetime | None = None,
) -> Exam:
    if available_from is not None:
        start = available_from
    elif available_until is not None:
        start = available_until - DAY
    else:
        start = NOW - DAY
    exam = Exam(
        id=exam_id,
        name=f"Exam {exam_id}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=start,
        available_until=available_until,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_invitation_and_attempt(
    db: Session,
    exam: Exam,
    *,
    expires_at: datetime,
    started_at: datetime,
    completed_at: datetime,
) -> None:
    candidate = Candidate(
        id=exam.id,
        first_name="Sara",
        last_name="Ahmadi",
        email=f"sara{exam.id}@example.com",
    )
    db.add(candidate)
    db.flush()
    invitation = ExamInvitation(
        id=exam.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=f"{exam.id:064x}",
        status=InvitationStatus.ACCEPTED,
        created_at=NOW - 10 * DAY,
        expires_at=expires_at,
    )
    db.add(invitation)
    db.flush()
    attempt = AssessmentAttempt(
        id=exam.id,
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.SUBMITTED,
        deadline_at=NOW + DAY,
        started_at=started_at,
        completed_at=completed_at,
    )
    db.add(attempt)
    db.flush()


def make_processing(
    db: Session,
    exam_id: int,
    status: RetentionProcessingStatus,
) -> AssessmentRetentionProcessing:
    """Create a processing record that satisfies the model's check constraints."""

    record = AssessmentRetentionProcessing(
        exam_id=exam_id,
        status=status,
        attempt_count=0 if status is RetentionProcessingStatus.PENDING else 1,
        processing_started_at=None
        if status is RetentionProcessingStatus.PENDING
        else NOW - 3 * DAY,
        processing_completed_at=NOW - 2 * DAY
        if status in (
            RetentionProcessingStatus.COMPLETED,
            RetentionProcessingStatus.FAILED,
        )
        else None,
        failure_category="TestFailure"
        if status is RetentionProcessingStatus.FAILED
        else None,
        lease_owner="worker"
        if status is RetentionProcessingStatus.IN_PROGRESS
        else None,
        lease_expires_at=NOW + DAY
        if status is RetentionProcessingStatus.IN_PROGRESS
        else None,
        heartbeat_at=NOW
        if status is RetentionProcessingStatus.IN_PROGRESS
        else None,
    )
    db.add(record)
    db.flush()
    return record


def test_deadline_is_exactly_90_days_after_available_until():
    deadline = eligibility.retention_deadline(NOW, retention_days=90)
    assert deadline == NOW + timedelta(days=90)
    assert deadline.tzinfo is not None


def test_retention_days_is_configurable_and_validated():
    assert eligibility.load_retention_days({}) == 90
    assert eligibility.load_retention_days({"RETENTION_DAYS": "30"}) == 30
    with pytest.raises(ValueError):
        eligibility.load_retention_days({"RETENTION_DAYS": "0"})
    with pytest.raises(ValueError):
        eligibility.load_retention_days({"RETENTION_DAYS": "invalid"})


def test_retention_deadline_honors_configured_env_window(monkeypatch):
    """Without an explicit window, the configured RETENTION_DAYS is applied."""

    monkeypatch.setenv("RETENTION_DAYS", "30")
    assert eligibility.retention_deadline(NOW) == NOW + timedelta(days=30)

    monkeypatch.setenv("RETENTION_DAYS", "90")
    assert eligibility.retention_deadline(NOW) == NOW + timedelta(days=90)


@pytest.mark.parametrize("invalid_days", [0, -1, -90, True, False])
def test_retention_deadline_rejects_invalid_windows(invalid_days):
    with pytest.raises(ValueError, match="retention_days"):
        eligibility.retention_deadline(NOW, retention_days=invalid_days)


def test_find_eligible_exams_honors_env_window_without_explicit_argument(db, monkeypatch):
    """The batch path reads RETENTION_DAYS when no window is passed."""

    hr = make_hr(db)
    # 45 days old: eligible under a 30-day window, not under 90.
    make_exam(db, hr, exam_id=1, available_until=NOW - 45 * DAY)
    db.commit()

    monkeypatch.setenv("RETENTION_DAYS", "90")
    assert eligibility.find_eligible_exams(db, now=NOW, batch_size=10) == []

    monkeypatch.setenv("RETENTION_DAYS", "30")
    results = eligibility.find_eligible_exams(db, now=NOW, batch_size=10)
    assert [item.exam_id for item in results] == [1]


def test_classify_requires_an_exam_identifier():
    with pytest.raises(ValueError, match="identifier"):
        eligibility.classify_retention_eligibility(
            SimpleNamespace(available_until=NOW), now=NOW
        )


def test_before_deadline_is_not_eligible():
    exam = SimpleNamespace(id=1, available_until=NOW)
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=89, hours=23), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.NOT_ELAPSED


def test_exact_deadline_is_eligible():
    exam = SimpleNamespace(id=1, available_until=NOW)
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=90), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE


def test_after_deadline_is_eligible():
    exam = SimpleNamespace(id=1, available_until=NOW)
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=91), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE


def test_missing_available_until_is_indeterminate():
    exam = SimpleNamespace(id=1, available_until=None)
    result = eligibility.classify_retention_eligibility(exam, now=NOW)
    assert result.status is eligibility.RetentionEligibility.INDETERMINATE
    assert result.retention_deadline is None


def test_invalid_available_until_is_indeterminate():
    exam = SimpleNamespace(id=1, available_until="not-a-datetime")
    result = eligibility.classify_retention_eligibility(exam, now=NOW)
    assert result.status is eligibility.RetentionEligibility.INDETERMINATE


def test_naive_available_until_is_interpreted_as_utc():
    naive = datetime(2026, 6, 15, 12, 0)
    result = eligibility.classify_retention_eligibility(
        SimpleNamespace(id=1, available_until=naive),
        now=NOW + timedelta(days=90),
        retention_days=90,
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE
    assert result.retention_deadline.tzinfo == timezone.utc


def test_non_utc_timezone_is_normalized_for_comparison():
    offset = timezone(timedelta(hours=3, minutes=30))
    local = NOW.astimezone(offset)
    result = eligibility.classify_retention_eligibility(
        SimpleNamespace(id=1, available_until=local),
        now=NOW + timedelta(days=90),
        retention_days=90,
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE
    assert result.retention_deadline == NOW + timedelta(days=90)


def test_completed_processing_is_already_processed():
    exam = SimpleNamespace(
        id=1,
        available_until=NOW,
        retention_processing=SimpleNamespace(
            status=RetentionProcessingStatus.COMPLETED
        ),
    )
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=100), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ALREADY_PROCESSED


def test_pending_processing_does_not_hide_eligibility():
    exam = SimpleNamespace(
        id=1,
        available_until=NOW,
        retention_processing=SimpleNamespace(
            status=RetentionProcessingStatus.PENDING
        ),
    )
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=90), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE


@pytest.mark.parametrize(
    "processing_status",
    [RetentionProcessingStatus.IN_PROGRESS, RetentionProcessingStatus.FAILED],
)
def test_unfinished_processing_states_remain_eligible(processing_status):
    """Only a Completed run suppresses eligibility; retries stay visible."""

    exam = SimpleNamespace(
        id=1,
        available_until=NOW,
        retention_processing=SimpleNamespace(status=processing_status),
    )
    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=90), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE


def test_invitation_expiry_does_not_change_deadline(db):
    hr = make_hr(db)
    exam = make_exam(db, hr, exam_id=1, available_until=NOW)
    make_invitation_and_attempt(
        db,
        exam,
        expires_at=NOW + 200 * DAY,
        started_at=NOW + 150 * DAY,
        completed_at=NOW + 151 * DAY,
    )
    db.commit()

    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=90), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.ELIGIBLE
    assert result.retention_deadline == NOW + timedelta(days=90)


def test_attempt_timestamps_do_not_change_deadline(db):
    hr = make_hr(db)
    exam = make_exam(db, hr, exam_id=1, available_until=NOW)
    make_invitation_and_attempt(
        db,
        exam,
        expires_at=NOW - 50 * DAY,
        started_at=NOW - 40 * DAY,
        completed_at=NOW - 39 * DAY,
    )
    db.commit()

    result = eligibility.classify_retention_eligibility(
        exam, now=NOW + timedelta(days=89), retention_days=90
    )
    assert result.status is eligibility.RetentionEligibility.NOT_ELAPSED
    assert result.retention_deadline == NOW + timedelta(days=90)


def test_find_eligible_exams_excludes_not_elapsed_and_processed(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 100 * DAY)
    make_exam(db, hr, exam_id=2, available_until=NOW - 10 * DAY)
    processed = make_exam(db, hr, exam_id=3, available_until=NOW - 200 * DAY)
    db.add(
        AssessmentRetentionProcessing(
            exam_id=processed.id,
            status=RetentionProcessingStatus.COMPLETED,
            processing_started_at=NOW - 100 * DAY,
            processing_completed_at=NOW - 99 * DAY,
            attempt_count=1,
        )
    )
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in results] == [1]


def test_find_eligible_exams_is_deterministic_and_bounded(db):
    hr = make_hr(db)
    for exam_id in range(1, 6):
        make_exam(db, hr, exam_id=exam_id, available_until=NOW - 100 * DAY)
    db.commit()

    first = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=2
    )
    assert [item.exam_id for item in first] == [1, 2]

    all_results = eligibility.classify_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in all_results] == [1, 2, 3, 4, 5]


def test_eligible_exam_is_returned_when_earlier_ids_are_not_eligible(db):
    """Regression: SQL cutoff must precede LIMIT to avoid batch starvation."""

    hr = make_hr(db)
    # IDs 1 and 2 are not yet due; ID 3 is due. A batch size of 2 would return
    # nothing if LIMIT were applied before the eligibility cutoff.
    make_exam(db, hr, exam_id=1, available_until=NOW - 10 * DAY)
    make_exam(db, hr, exam_id=2, available_until=NOW - 1 * DAY)
    make_exam(db, hr, exam_id=3, available_until=NOW - 100 * DAY)
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=2
    )
    assert [item.exam_id for item in results] == [3]


def test_completed_records_do_not_starve_later_eligible_exams(db):
    """Regression: completed exams must be excluded before LIMIT is applied."""

    hr = make_hr(db)
    for exam_id in (1, 2, 3):
        make_exam(db, hr, exam_id=exam_id, available_until=NOW - 200 * DAY)
        make_processing(db, exam_id, RetentionProcessingStatus.COMPLETED)
    make_exam(db, hr, exam_id=4, available_until=NOW - 200 * DAY)
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=2
    )
    assert [item.exam_id for item in results] == [4]
    assert all(
        item.status is eligibility.RetentionEligibility.ELIGIBLE
        for item in results
    )


@pytest.mark.parametrize(
    "processing_status",
    [
        RetentionProcessingStatus.PENDING,
        RetentionProcessingStatus.IN_PROGRESS,
        RetentionProcessingStatus.FAILED,
    ],
)
def test_unfinished_processing_states_are_not_excluded_by_sql(db, processing_status):
    """Only COMPLETED records are filtered out before LIMIT."""

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_processing(db, 1, processing_status)
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in results] == [1]


def test_exact_deadline_is_eligible_through_db_query(db):
    """The SQL cutoff uses <=, so an exam exactly at the deadline is eligible."""

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 90 * DAY)
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in results] == [1]


def test_sql_and_python_agree_for_non_utc_stored_timestamp(db):
    """A non-UTC available_until must classify the same in SQL and Python."""

    hr = make_hr(db)
    offset = timezone(timedelta(hours=3, minutes=30))
    local_deadline = (NOW - 100 * DAY).astimezone(offset)
    exam = make_exam(db, hr, exam_id=1, available_until=local_deadline)
    db.commit()

    results = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in results] == [1]

    single = eligibility.classify_retention_eligibility(
        exam, now=NOW, retention_days=90
    )
    assert single.status is eligibility.RetentionEligibility.ELIGIBLE
    # SQLite drops tzinfo on round-trip, so the stored wall-clock is
    # interpreted as UTC (the project convention). The deadline must still be
    # exactly 90 days after that stored value, consistent with the SQL cutoff.
    assert single.retention_deadline - single.available_until == timedelta(days=90)


def test_ineligible_exams_are_never_returned_as_eligible(db):
    """Only exams past their own deadline may appear in eligible results."""

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    db.commit()

    eligible = eligibility.find_eligible_exams(
        db, now=NOW, retention_days=90, batch_size=10
    )
    assert [item.exam_id for item in eligible] == [1]

    # available_until is NOT NULL in the schema, so a missing value is tested
    # at the service boundary rather than through the ORM. This proves only
    # that classification is safe; there is no reporting API for such exams.
    missing = SimpleNamespace(id=2, available_until=None)
    result = eligibility.classify_retention_eligibility(missing, now=NOW)
    assert result.status is eligibility.RetentionEligibility.INDETERMINATE
    assert result.retention_deadline is None


def test_batch_size_must_be_positive(db):
    with pytest.raises(ValueError, match="batch_size"):
        eligibility.find_eligible_exams(db, now=NOW, batch_size=0)


def test_service_is_read_only(db):
    """Eligibility evaluation must not create, update, or delete records."""

    hr = make_hr(db)
    exam = make_exam(db, hr, exam_id=1, available_until=NOW - 100 * DAY)
    processing = make_processing(db, 1, RetentionProcessingStatus.PENDING)
    db.commit()

    def snapshot():
        db.expire_all()
        current_exam = db.get(Exam, 1)
        current_processing = db.get(AssessmentRetentionProcessing, processing.id)
        return (
            db.query(Exam).count(),
            db.query(AssessmentRetentionProcessing).count(),
            db.query(AssessmentAttempt).count(),
            current_exam.name,
            current_exam.status,
            current_exam.available_from,
            current_exam.available_until,
            current_processing.status,
            current_processing.attempt_count,
            current_processing.processing_started_at,
            current_processing.processing_completed_at,
            current_processing.failure_category,
            current_processing.lease_owner,
        )

    before = snapshot()
    eligibility.find_eligible_exams(db, now=NOW, retention_days=90, batch_size=10)
    db.commit()
    after = snapshot()

    assert after == before
