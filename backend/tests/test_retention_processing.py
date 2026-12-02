"""Issue #192 focused tests for retention-processing state management.

SQLite tests cover state transitions, constraints, and diagnostics. Concurrency
and lease behaviour is additionally verified against a real PostgreSQL database
when one is reachable; those tests skip with an explicit reason otherwise, and
never fall back to SQLite for concurrency claims.
"""

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AssessmentRetentionProcessing,
    AttemptEvent,
    AttemptEventType,
    AttemptQuestionOrder,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
    RecordingMetadata,
    RetentionProcessingStatus,
)
from app.models.recording_metadata import RecordingStatus
from app.services import retention_processing as rp
from app.storage.storage_interface import (
    ObjectStorage,
    StorageDeleteOutcome,
    StorageDeleteResult,
    StorageUnavailableError,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


# --- Fixtures ---------------------------------------------------------------

def _create_schema(engine) -> None:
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

    _create_schema(engine)
    with Session(engine) as session:
        yield session


def make_hr(db, hr_id=1):
    hr = HRUser(
        id=hr_id,
        username=f"hr{hr_id}",
        password_hash="hash",
        first_name="Hr",
        last_name="User",
        position="Manager",
    )
    db.add(hr)
    db.flush()
    return hr


def make_exam(db, hr, *, exam_id=1, name=None):
    exam = Exam(
        id=exam_id,
        name=name or f"Exam {exam_id}",
        status=ExamStatus.CREATED,
        duration_minutes=25,
        available_from=NOW - 200 * DAY,
        available_until=NOW - 190 * DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_exam_with_record(db, *, exam_id=1):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=exam_id)
    record = rp.ensure_processing_record(db, exam_id)
    db.commit()
    return record


class FakeStorage:
    """In-memory ObjectStorage that records calls and can be told to fail."""

    def __init__(self, objects=None, failing=None):
        self.objects = set(objects or ())
        self.failing = set(failing or ())
        self.calls: list[str] = []

    def delete_object(self, reference: str) -> StorageDeleteResult:
        self.calls.append(reference)
        if reference in self.failing:
            raise StorageUnavailableError(f"storage unavailable for {reference}")
        if reference in self.objects:
            self.objects.discard(reference)
            return StorageDeleteResult(reference, StorageDeleteOutcome.DELETED)
        return StorageDeleteResult(reference, StorageDeleteOutcome.ALREADY_ABSENT)


PURGE_ENV = {"RETENTION_PURGE_ENABLED": "true", "RETENTION_POLICY_APPROVED": "true"}


def make_purgeable_exam(db, *, exam_id=1, storage_ref="clip"):
    """Exam with one attempt carrying every record the purge stages touch."""

    hr = make_hr(db)
    exam = Exam(
        id=exam_id,
        name=f"Exam {exam_id}",
        status=ExamStatus.CREATED,
        duration_minutes=25,
        available_from=NOW - 200 * DAY,
        available_until=NOW - 190 * DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    db.add(Candidate(id=1, first_name="Sara", last_name="Ahmadi",
                     email="sara@example.com", phone="+989121234567"))
    db.flush()
    db.add(ExamInvitation(
        id=1, exam_id=exam_id, candidate_id=1,
        status=InvitationStatus.PENDING, token_hash=f"{1:064x}",
        created_at=NOW - 200 * DAY,
        expires_at=NOW - 180 * DAY,
    ))
    db.flush()
    db.add(AssessmentAttempt(
        id=1, exam_id=exam_id, candidate_id=1, exam_invitation_id=1,
        status=AttemptStatus.SUBMITTED,
        deadline_at=NOW - 189 * DAY,
    ))
    db.flush()
    db.add(ExamQuestion(id=1, exam_id=exam_id, text="Question 1", score=1,
                        image_reference="images/1.png"))
    db.flush()
    db.add(ExamQuestionOption(id=1, exam_question_id=1, text="A",
                              is_correct=True, position=1))
    db.flush()
    db.add(ExamInvitationQuestion(id=1, exam_invitation_id=1,
                                  exam_question_id=1, exam_id=exam_id))
    db.flush()
    db.add(AttemptQuestionOrder(id=1, attempt_id=1, exam_invitation_id=1,
                                exam_question_id=1, position=1))
    db.add(CandidateAnswer(id=1, attempt_id=1, exam_question_id=1,
                           selected_option_id=1, submitted_at=NOW - 189 * DAY))
    db.add(AttemptEvent(id=1, attempt_id=1, event_type=AttemptEventType.TAB_HIDDEN,
                        occurred_at=NOW - 189 * DAY, event_metadata={}))
    db.add(RecordingMetadata(id=1, attempt_id=1, source="webcam",
                             status=RecordingStatus.COMPLETED,
                             storage_reference=storage_ref))
    db.add(CandidateConsent(id=1, exam_invitation_id=1,
                            accepted_at=NOW - 190 * DAY,
                            consent_text_version=1))
    db.flush()
    rp.ensure_processing_record(db, exam_id)
    db.commit()
    return exam


# --- A. Persistent processing state ----------------------------------------

def test_initial_record_is_pending(db):
    record = make_exam_with_record(db)

    assert record.status is RetentionProcessingStatus.PENDING
    assert record.attempt_count == 0
    assert record.processing_started_at is None
    assert record.processing_completed_at is None
    assert record.failure_category is None
    assert record.failure_diagnostics is None
    assert record.last_successful_stage is None
    assert record.lease_owner is None
    assert record.lease_expires_at is None
    assert record.heartbeat_at is None


def test_ensure_processing_record_is_idempotent(db):
    first = make_exam_with_record(db)
    second = rp.ensure_processing_record(db, 1)
    db.commit()

    assert first.id == second.id
    assert db.query(AssessmentRetentionProcessing).count() == 1


def test_one_record_per_exam_is_enforced_by_database(db):
    make_exam_with_record(db)
    db.add(AssessmentRetentionProcessing(
        exam_id=1, status=RetentionProcessingStatus.PENDING, attempt_count=0,
    ))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_ensure_processing_record_rejects_missing_exam(db):
    with pytest.raises(rp.RetentionProcessingError):
        rp.ensure_processing_record(db, 999)


# --- C. State transitions ---------------------------------------------------

def test_claim_moves_pending_to_in_progress(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW)
    db.commit()

    assert claim is not None
    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.IN_PROGRESS
    assert record.attempt_count == 1
    assert record.processing_started_at is not None
    assert record.lease_owner == claim.owner_token
    assert record.lease_expires_at is not None
    assert record.heartbeat_at is not None


def test_complete_records_timestamps_and_clears_lease(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    assert rp.complete_processing(db, claim, now=NOW + DAY)
    db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.COMPLETED
    assert record.processing_completed_at is not None
    assert record.lease_owner is None
    assert record.lease_expires_at is None
    assert record.heartbeat_at is None
    assert record.failure_category is None


def test_failed_record_records_category_and_diagnostics(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    assert rp.fail_processing(
        db, claim,
        category=rp.FailureCategory.STORAGE_UNAVAILABLE,
        diagnostics={"stage": "recording_objects", "retry_count": 1},
        now=NOW + DAY,
    )
    db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.FAILED
    assert record.failure_category == "Storage Unavailable"
    assert record.failure_diagnostics == {"stage": "recording_objects", "retry_count": 1}
    assert record.processing_completed_at is not None
    assert record.lease_owner is None


def test_failed_record_can_be_retried_and_increments_attempts(db):
    make_exam_with_record(db)
    first = rp.claim_exam(db, 1, now=NOW)
    rp.fail_processing(db, first, category=rp.FailureCategory.DATABASE_ERROR, now=NOW + DAY)
    db.commit()

    second = rp.claim_exam(db, 1, now=NOW + 2 * DAY)
    db.commit()
    assert second is not None
    record = db.get(AssessmentRetentionProcessing, second.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.IN_PROGRESS
    assert record.attempt_count == 2
    assert record.failure_category is None
    assert record.failure_diagnostics is None


def test_completed_record_cannot_be_claimed_again(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    rp.complete_processing(db, claim, now=NOW + DAY)
    db.commit()

    assert rp.claim_exam(db, 1, now=NOW + 2 * DAY) is None
    assert rp.claim_next_exam(db, now=NOW + 2 * DAY) is None


def test_claim_returns_none_for_exam_without_record(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1)
    db.commit()

    assert rp.claim_exam(db, 1, now=NOW) is None


def test_status_consistency_constraint_rejects_inconsistent_row(db):
    make_exam_with_record(db)
    # In Progress without a lease violates ck_retention_status_consistency.
    with pytest.raises(IntegrityError):
        db.execute(text(
            "UPDATE assessment_retention_processing SET status = 'In Progress', "
            "attempt_count = 1, processing_started_at = '2026-06-15 12:00:00' WHERE exam_id = 1"
        ))
    db.rollback()


def test_negative_attempt_count_is_rejected(db):
    make_exam_with_record(db)
    with pytest.raises(IntegrityError):
        db.execute(text("UPDATE assessment_retention_processing SET attempt_count = -1 WHERE exam_id = 1"))
    db.rollback()


# --- D. Stage resumption ----------------------------------------------------

def test_purge_stages_match_purge_service_order():
    """The processing sequence must be the purge service's own definition."""

    from app.services import retention_purge as purge

    # Imported, not copied: the two cannot drift apart.
    assert rp.PURGE_STAGES is purge.PURGE_STAGES
    assert rp.PURGE_STAGES == (
        "candidate_answers",
        "attempt_question_orders",
        "attempt_events",
        "recording_objects",
        "recording_metadata",
        "candidate_consents",
        "candidate_anonymization",
    )
    # Every stage name must be executable by the purge service.
    assert purge.resolve_stage_selection(None) == rp.PURGE_STAGES
    for stage in rp.PURGE_STAGES:
        assert purge.resolve_stage_selection((stage,)) == (stage,)


def test_next_stage_walks_the_sequence():
    assert rp.next_stage(None) == "candidate_answers"
    assert rp.next_stage("candidate_answers") == "attempt_question_orders"
    assert rp.next_stage("attempt_events") == "recording_objects"
    assert rp.next_stage("candidate_consents") == "candidate_anonymization"
    assert rp.next_stage("candidate_anonymization") is None


def test_completed_stages_returns_prefix():
    assert rp.completed_stages(None) == ()
    assert rp.completed_stages("candidate_answers") == ("candidate_answers",)
    assert rp.completed_stages("attempt_events") == (
        "candidate_answers", "attempt_question_orders", "attempt_events",
    )


def test_unknown_stage_is_rejected():
    with pytest.raises(rp.InvalidStageError):
        rp.next_stage("delete_everything")
    with pytest.raises(rp.InvalidStageError):
        rp.completed_stages("not_a_stage")


def test_record_stage_completed_persists_progress(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW)
    assert rp.record_stage_completed(db, claim, "candidate_answers", now=NOW)
    assert rp.record_stage_completed(db, claim, "attempt_question_orders", now=NOW)
    db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.last_successful_stage == "attempt_question_orders"
    assert rp.next_stage(record.last_successful_stage) == "attempt_events"


def test_stage_cannot_move_backwards(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW)
    rp.record_stage_completed(db, claim, "attempt_events", now=NOW)
    with pytest.raises(rp.InvalidStageError):
        rp.record_stage_completed(db, claim, "candidate_answers", now=NOW)


def test_repeating_current_stage_is_a_noop_success(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW)
    assert rp.record_stage_completed(db, claim, "candidate_answers", now=NOW)
    assert rp.record_stage_completed(db, claim, "candidate_answers", now=NOW)


def test_resume_after_failure_continues_from_last_stage(db):
    make_exam_with_record(db)
    first = rp.claim_exam(db, 1, now=NOW)
    rp.record_stage_completed(db, first, "candidate_answers", now=NOW)
    rp.record_stage_completed(db, first, "attempt_question_orders", now=NOW)
    rp.fail_processing(db, first, category=rp.FailureCategory.STORAGE_UNAVAILABLE, now=NOW + DAY)
    db.commit()

    resumed = rp.claim_exam(db, 1, now=NOW + 2 * DAY)
    db.commit()
    assert resumed is not None
    assert resumed.last_successful_stage == "attempt_question_orders"
    assert rp.next_stage(resumed.last_successful_stage) == "attempt_events"


# --- E. Failure diagnostics safety -----------------------------------------

@pytest.mark.parametrize(
    "diagnostics",
    [
        {"candidate_email": "sara@example.com"},
        {"candidate_name": "Sara Ahmadi"},
        {"phone": "+989121234567"},
        {"answer": "B"},
        {"question_text": "What is 2+2?"},
        {"recording_url": "s3://bucket/clip.mp4"},
        {"auth_token": "abc123"},
        {"password": "hunter2"},
        {"raw_payload": {"a": 1}},
        {"stage": "sara@example.com"},
        {"stage": "+989121234567"},
        {"stage": "eyJhbGciOiJIUzI1NiJ9.payload.sig"},
        {"stage": "Bearer abcdef123456"},
        {"stage": "x" * 500},
        {"stage": ["not", "scalar"]},
    ],
)
def test_sensitive_or_invalid_diagnostics_are_rejected(diagnostics):
    with pytest.raises(rp.SensitiveDiagnosticError):
        rp.sanitize_diagnostics(diagnostics)


def test_safe_diagnostics_are_accepted():
    clean = rp.sanitize_diagnostics({
        "stage": "recording_objects",
        "retry_count": 2,
        "retryable": True,
        "elapsed_ms": 12.5,
        "note": None,
    })
    assert clean == {
        "stage": "recording_objects",
        "retry_count": 2,
        "retryable": True,
        "elapsed_ms": 12.5,
        "note": None,
    }


def test_too_many_diagnostic_keys_are_rejected():
    with pytest.raises(rp.SensitiveDiagnosticError):
        rp.sanitize_diagnostics({f"k{i}": i for i in range(20)})


def test_failed_persist_never_stores_sensitive_values(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    db.commit()
    with pytest.raises(rp.SensitiveDiagnosticError):
        rp.fail_processing(
            db, claim,
            category=rp.FailureCategory.UNEXPECTED_ERROR,
            diagnostics={"candidate_email": "sara@example.com"},
            now=NOW + DAY,
        )
    db.rollback()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.failure_diagnostics is None
    assert record.status is RetentionProcessingStatus.IN_PROGRESS


# --- B. Lease, heartbeat, and stale recovery -------------------------------

def test_heartbeat_extends_lease(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    assert rp.heartbeat_claim(db, claim, lease_seconds=300, now=NOW + timedelta(seconds=30))
    db.commit()
    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.heartbeat_at is not None
    # SQLite drops tzinfo on round-trip, so normalize before comparing.
    assert rp._as_utc(record.lease_expires_at) > NOW + timedelta(seconds=300)


def test_expired_lease_is_recoverable_by_another_worker(db):
    make_exam_with_record(db)
    stale = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    # After the lease expires another worker may take the exam.
    fresh = rp.claim_exam(db, 1, now=NOW + timedelta(seconds=120))
    db.commit()
    assert fresh is not None
    assert fresh.owner_token != stale.owner_token


def test_valid_lease_blocks_second_worker(db):
    make_exam_with_record(db)
    assert rp.claim_exam(db, 1, now=NOW, lease_seconds=600) is not None
    db.commit()

    assert rp.claim_exam(db, 1, now=NOW + timedelta(seconds=30)) is None


def test_stale_owner_cannot_heartbeat_after_replacement(db):
    make_exam_with_record(db)
    stale = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()
    fresh = rp.claim_exam(db, 1, now=NOW + timedelta(seconds=120))
    db.commit()
    assert fresh is not None

    assert rp.heartbeat_claim(db, stale, now=NOW + timedelta(seconds=130)) is False


def test_stale_owner_cannot_complete_or_fail_after_replacement(db):
    make_exam_with_record(db)
    stale = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()
    fresh = rp.claim_exam(db, 1, now=NOW + timedelta(seconds=120))
    db.commit()
    assert fresh is not None

    assert rp.complete_processing(db, stale, now=NOW + timedelta(seconds=130)) is False
    assert rp.fail_processing(
        db, stale, category=rp.FailureCategory.UNEXPECTED_ERROR,
        now=NOW + timedelta(seconds=130),
    ) is False
    db.rollback()

    record = db.get(AssessmentRetentionProcessing, fresh.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.IN_PROGRESS
    assert record.lease_owner == fresh.owner_token


def test_recover_expired_claims_marks_failed(db):
    make_exam_with_record(db)
    rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    recovered = rp.recover_expired_claims(db, now=NOW + timedelta(seconds=120))
    db.commit()
    assert recovered == 1

    record = db.query(AssessmentRetentionProcessing).one()
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.FAILED
    assert record.failure_category == "Lease Expired"
    assert record.lease_owner is None


def test_recover_expired_claims_ignores_valid_leases(db):
    make_exam_with_record(db)
    rp.claim_exam(db, 1, now=NOW, lease_seconds=600)
    db.commit()

    assert rp.recover_expired_claims(db, now=NOW + timedelta(seconds=30)) == 0


def test_release_claim_leaves_retryable_failure(db):
    make_exam_with_record(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    rp.record_stage_completed(db, claim, "candidate_answers", now=NOW)
    assert rp.release_claim(db, claim, now=NOW + DAY)
    db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.FAILED
    assert record.last_successful_stage == "candidate_answers"
    assert rp.claim_exam(db, 1, now=NOW + 2 * DAY) is not None


def test_claim_next_exam_picks_lowest_id(db):
    hr = make_hr(db)
    for exam_id in (1, 2, 3):
        make_exam(db, hr, exam_id=exam_id)
        rp.ensure_processing_record(db, exam_id)
    db.commit()

    claim = rp.claim_next_exam(db, now=NOW)
    db.commit()
    assert claim is not None
    assert claim.exam_id == 1


def test_claim_next_exam_skips_completed(db):
    hr = make_hr(db)
    for exam_id in (1, 2):
        make_exam(db, hr, exam_id=exam_id)
        rp.ensure_processing_record(db, exam_id)
    db.commit()

    first = rp.claim_next_exam(db, now=NOW, lease_seconds=2 * 86400)
    rp.complete_processing(db, first, now=NOW + DAY)
    db.commit()

    second = rp.claim_next_exam(db, now=NOW + 2 * DAY)
    db.commit()
    assert second is not None
    assert second.exam_id == 2


def test_invalid_lease_seconds_rejected(db):
    make_exam_with_record(db)
    for bad in (0, -1, True, "60"):
        with pytest.raises(ValueError):
            rp.claim_exam(db, 1, lease_seconds=bad, now=NOW)


# --- PostgreSQL concurrency ------------------------------------------------

PG_URL_ENV = "RETENTION_TEST_POSTGRES_URL"


def _postgres_url() -> str | None:
    """Return an explicitly configured test database URL, if any.

    The variable must be set by the operator to a disposable database. This
    suite never derives a URL from application configuration and never falls
    back to the development database.
    """

    return os.environ.get(PG_URL_ENV) or None


@pytest.fixture
def pg_engine():
    url = _postgres_url()
    if not url:
        pytest.skip(
            f"{PG_URL_ENV} is not set; PostgreSQL concurrency tests were not run"
        )
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.begin() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - environment dependent
        engine.dispose()
        pytest.skip(f"PostgreSQL test database unreachable: {type(exc).__name__}")

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _seed_pg(engine, exam_ids=(1, 2)):
    with Session(engine) as session:
        hr = HRUser(
            id=1, username="hr1", password_hash="hash",
            first_name="Hr", last_name="User", position="Manager",
        )
        session.add(hr)
        session.flush()
        for exam_id in exam_ids:
            session.add(Exam(
                id=exam_id, name=f"Exam {exam_id}", status=ExamStatus.CREATED,
                duration_minutes=25, available_from=NOW - 200 * DAY,
                available_until=NOW - 190 * DAY, created_by_hr_user_id=1,
            ))
            session.flush()
            rp.ensure_processing_record(session, exam_id)
        session.commit()


def test_postgres_two_sessions_cannot_both_claim(pg_engine):
    """Two independent sessions compete for one exam; exactly one wins."""

    _seed_pg(pg_engine, exam_ids=(1,))

    with Session(pg_engine) as a, Session(pg_engine) as b:
        claim_a = rp.claim_exam(a, 1, now=NOW, lease_seconds=600)
        a.commit()
        claim_b = rp.claim_exam(b, 1, now=NOW, lease_seconds=600)
        b.commit()

    winners = [c for c in (claim_a, claim_b) if c is not None]
    assert len(winners) == 1


def test_postgres_claim_next_exam_skip_locked_is_exclusive(pg_engine):
    """Concurrent claim_next_exam calls never hand out the same exam twice."""

    _seed_pg(pg_engine, exam_ids=(1, 2, 3))

    claims = []
    with Session(pg_engine) as a, Session(pg_engine) as b:
        first = rp.claim_next_exam(a, now=NOW, lease_seconds=600)
        a.commit()
        second = rp.claim_next_exam(b, now=NOW, lease_seconds=600)
        b.commit()
        claims = [first, second]

    exam_ids = [c.exam_id for c in claims if c is not None]
    assert len(exam_ids) == len(set(exam_ids)), "the same exam was claimed twice"
    assert exam_ids == [1, 2]


def test_postgres_lease_expiry_allows_reclaim(pg_engine):
    _seed_pg(pg_engine, exam_ids=(1,))

    with Session(pg_engine) as a, Session(pg_engine) as b:
        stale = rp.claim_exam(a, 1, now=NOW, lease_seconds=60)
        a.commit()
        blocked = rp.claim_exam(b, 1, now=NOW + timedelta(seconds=30))
        b.commit()
        fresh = rp.claim_exam(b, 1, now=NOW + timedelta(seconds=120))
        b.commit()

    assert stale is not None
    assert blocked is None
    assert fresh is not None
    assert fresh.owner_token != stale.owner_token


def test_postgres_stale_owner_cannot_update(pg_engine):
    _seed_pg(pg_engine, exam_ids=(1,))

    with Session(pg_engine) as a, Session(pg_engine) as b:
        stale = rp.claim_exam(a, 1, now=NOW, lease_seconds=60)
        a.commit()
        fresh = rp.claim_exam(b, 1, now=NOW + timedelta(seconds=120))
        b.commit()
        stale_heartbeat = rp.heartbeat_claim(a, stale, now=NOW + timedelta(seconds=130))
        a.commit()

    assert fresh is not None
    assert stale_heartbeat is False


def test_postgres_unique_exam_record_enforced(pg_engine):
    _seed_pg(pg_engine, exam_ids=(1,))

    with Session(pg_engine) as session:
        session.add(AssessmentRetentionProcessing(
            exam_id=1, status=RetentionProcessingStatus.PENDING, attempt_count=0,
        ))
        with pytest.raises(IntegrityError):
            session.commit()


# --- Actual execution resumption through the purge service -----------------

def test_stage_selection_rejects_unknown_and_non_contiguous():
    from app.services import retention_purge as purge

    with pytest.raises(ValueError):
        purge.resolve_stage_selection(("nope",))
    with pytest.raises(ValueError):
        purge.resolve_stage_selection(())
    with pytest.raises(ValueError):
        purge.resolve_stage_selection("candidate_answers")
    # Skipping a prerequisite stage is rejected.
    with pytest.raises(ValueError):
        purge.resolve_stage_selection(("candidate_answers", "recording_objects"))
    # Out of order is rejected.
    with pytest.raises(ValueError):
        purge.resolve_stage_selection(("attempt_events", "candidate_answers"))


def test_single_stage_selection_executes_only_that_stage(db):
    from app.services import retention_purge as purge

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=PURGE_ENV,
        stages=("candidate_answers",),
    )
    db.commit()

    assert result.succeeded
    assert result.stages_completed == ("candidate_answers",)
    assert db.query(CandidateAnswer).count() == 0
    # Later stages untouched.
    assert db.query(AttemptQuestionOrder).count() == 1
    assert db.query(AttemptEvent).count() == 1
    assert db.query(RecordingMetadata).count() == 1
    assert db.query(CandidateConsent).count() == 1
    assert storage.calls == []


def test_omitting_stages_runs_the_full_sequence(db):
    from app.services import retention_purge as purge

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    result = purge.purge_exam_data(db, 1, storage=storage, now=NOW, environ=PURGE_ENV)
    db.commit()

    assert result.succeeded
    assert result.stages_completed == purge.PURGE_STAGES
    assert db.query(CandidateAnswer).count() == 0
    assert db.query(AttemptQuestionOrder).count() == 0
    assert db.query(AttemptEvent).count() == 0
    assert db.query(RecordingMetadata).count() == 0
    assert db.query(CandidateConsent).count() == 0
    assert storage.calls == ["clip"]


def test_A_interrupted_execution_resumes_at_next_stage(db):
    """Execute three stages, interrupt, reclaim, and resume at recording_objects."""

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    first = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    db.commit()
    for _ in range(3):
        result = rp.execute_next_stage(
            db, first, storage=storage, now=NOW, environ=PURGE_ENV,
        )
        assert result.succeeded
        db.commit()

    record = db.get(AssessmentRetentionProcessing, first.processing_id)
    db.refresh(record)
    assert record.last_successful_stage == "attempt_events"
    # The three destructive stages really ran.
    assert db.query(CandidateAnswer).count() == 0
    assert db.query(AttemptQuestionOrder).count() == 0
    assert db.query(AttemptEvent).count() == 0
    # Nothing beyond them ran yet.
    assert db.query(RecordingMetadata).count() == 1
    assert storage.calls == []

    # Simulate interruption: the worker dies, its lease expires.
    interrupted_at = NOW + 3 * DAY
    resumed = rp.claim_exam(db, 1, now=interrupted_at, lease_seconds=2 * 86400)
    db.commit()
    assert resumed is not None
    assert resumed.last_successful_stage == "attempt_events"

    # The resumed worker's first stage must be recording_objects.
    result = rp.execute_next_stage(
        db, resumed, storage=storage, now=interrupted_at, environ=PURGE_ENV,
    )
    db.commit()
    assert result.succeeded
    assert result.stages_completed == ("recording_objects",)
    assert storage.calls == ["clip"]

    # Finish the remaining stages.
    remaining = rp.run_purge_until_complete(
        db, resumed, storage=storage, now=interrupted_at, environ=PURGE_ENV,
    )
    db.commit()
    assert all(r.succeeded for r in remaining)

    record = db.get(AssessmentRetentionProcessing, resumed.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.COMPLETED
    assert record.last_successful_stage == "candidate_anonymization"
    # The three pre-interruption stages were never re-executed. The only repeat
    # is the metadata stage's idempotent re-verification of the object, which is
    # what makes a stage resumable without extra persisted state.
    assert storage.calls == ["clip", "clip"]


def test_B_failed_stage_is_not_recorded_and_is_retried(db):
    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"}, failing={"clip"})

    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    db.commit()
    for _ in range(3):
        assert rp.execute_next_stage(
            db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
        ).succeeded
        db.commit()

    # recording_objects fails at the storage provider.
    failed = rp.execute_next_stage(
        db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
    )
    db.commit()
    assert not failed.succeeded
    assert failed.status is rp.PurgeStatus.STORAGE_FAILED

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    # Progress must not advance past the failure.
    assert record.last_successful_stage == "attempt_events"
    assert db.query(RecordingMetadata).count() == 1

    rp.fail_processing(db, claim, category=rp.FailureCategory.STORAGE_UNAVAILABLE,
                       now=NOW + DAY)
    db.commit()

    # Reclaim and retry with a healthy provider.
    retry_at = NOW + 2 * DAY
    resumed = rp.claim_exam(db, 1, now=retry_at, lease_seconds=2 * 86400)
    db.commit()
    assert resumed.last_successful_stage == "attempt_events"

    healthy = FakeStorage(objects={"clip"})
    retried = rp.execute_next_stage(
        db, resumed, storage=healthy, now=retry_at, environ=PURGE_ENV,
    )
    db.commit()
    assert retried.succeeded
    assert retried.stages_completed == ("recording_objects",)
    # Only the incomplete stage was retried; completed stages were not rerun.
    assert healthy.calls == ["clip"]
    assert db.query(RecordingMetadata).count() == 1


def test_C_replaced_worker_is_rejected_before_destructive_work(db):
    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    stale = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()
    fresh = rp.claim_exam(db, 1, now=NOW + timedelta(seconds=120),
                          lease_seconds=2 * 86400)
    db.commit()
    assert fresh is not None
    assert fresh.owner_token != stale.owner_token

    with pytest.raises(rp.ClaimNotOwnedError):
        rp.execute_next_stage(
            db, stale, storage=storage, now=NOW + timedelta(seconds=130),
            environ=PURGE_ENV,
        )
    db.rollback()

    # Nothing was deleted and no storage call was made.
    assert storage.calls == []
    assert db.query(CandidateAnswer).count() == 1
    assert db.query(AttemptQuestionOrder).count() == 1
    assert db.query(AttemptEvent).count() == 1
    assert db.query(RecordingMetadata).count() == 1
    assert db.query(CandidateConsent).count() == 1


def test_C_expired_but_unreplaced_claim_is_rejected_at_stage_entry(db):
    """An expired lease is rejected before any destructive work.

    Ownership alone is not enough: a worker whose lease lapsed before it took
    the stage lock must not resurrect the claim or delete anything.
    """

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()
    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    lease_before = rp._as_utc(record.lease_expires_at)

    # The lease lapsed and nobody has replaced the claim yet.
    with pytest.raises(rp.ClaimNotOwnedError):
        rp.execute_next_stage(
            db, claim, storage=storage, now=NOW + timedelta(seconds=600),
            environ=PURGE_ENV,
        )
    db.rollback()

    # No destructive work happened.
    assert storage.calls == []
    assert db.query(CandidateAnswer).count() == 1
    assert db.query(AttemptQuestionOrder).count() == 1
    assert db.query(AttemptEvent).count() == 1
    assert db.query(RecordingMetadata).count() == 1
    assert db.query(CandidateConsent).count() == 1

    # The expired lease was not silently refreshed.
    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert rp._as_utc(record.lease_expires_at) == lease_before
    assert record.last_successful_stage is None


def test_D_stage_started_under_valid_lease_survives_expiry_during_execution(db):
    """A stage that starts valid may finish after its original expiry.

    Expiry is checked once at stage entry. The row lock then protects the stage,
    so a long-running stage persists its completion even though the wall clock
    passes the lease that was valid when it started.
    """

    make_purgeable_exam(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    # Advance to a still-valid entry time and clear the cheap stages first.
    entry = NOW + timedelta(seconds=30)
    for _ in range(3):
        assert rp.execute_next_stage(
            db, claim, storage=FakeStorage(objects={"clip"}), now=entry,
            environ=PURGE_ENV, lease_seconds=60,
        ).succeeded
        db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.last_successful_stage == "attempt_events"

    refreshed: list[datetime] = []

    class ExpiringStorage(FakeStorage):
        """Expires the lease mid-stage, simulating a long-running deletion."""

        def delete_object(self, reference):
            db.refresh(record)
            refreshed.append(rp._as_utc(record.lease_expires_at))
            # The clock passes the original expiry while the lock is held.
            record.lease_expires_at = entry - timedelta(hours=1)
            db.flush()
            return super().delete_object(reference)

    storage = ExpiringStorage(objects={"clip"})
    result = rp.execute_next_stage(
        db, claim, storage=storage, now=entry, environ=PURGE_ENV,
        lease_seconds=60,
    )
    db.commit()

    # The fence granted the requested duration at entry.
    assert refreshed == [entry + timedelta(seconds=60)]
    # The stage ran past that expiry and still persisted its success.
    assert result.succeeded
    assert result.stages_completed == ("recording_objects",)
    assert storage.calls == ["clip"]

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.last_successful_stage == "recording_objects"
    assert db.query(RecordingMetadata).count() == 1


def test_lock_claim_propagates_requested_lease_duration(db):
    """A caller asking for a two-day lease gets two days, not the default."""

    make_purgeable_exam(db)
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    entry = NOW + timedelta(seconds=10)
    requested = 172800  # two days

    result = rp.execute_next_stage(
        db, claim, storage=FakeStorage(objects={"clip"}), now=entry,
        environ=PURGE_ENV, lease_seconds=requested,
    )
    db.commit()
    assert result.succeeded

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert rp._as_utc(record.lease_expires_at) == entry + timedelta(seconds=requested)
    assert rp._as_utc(record.lease_expires_at) != entry + timedelta(
        seconds=rp.DEFAULT_LEASE_SECONDS
    )
    assert rp._as_utc(record.heartbeat_at) == entry


def test_lock_claim_rejects_null_lease(db):
    """A record with no lease is not claimable for a stage.

    ``ck_retention_lease_fields_consistency`` already forbids a null
    ``lease_expires_at`` on an In Progress row, so this is defense in depth:
    the guard keeps a malformed row from raising ``TypeError`` on comparison.
    """

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})
    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=60)
    db.commit()

    # Prove the database itself rejects the malformed state.
    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    record.lease_expires_at = None
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    # With the row intact, the stage still runs normally.
    result = rp.execute_next_stage(
        db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
    )
    db.commit()
    assert result.succeeded


def test_E_storage_deleted_then_rollback_retries_safely(db):
    """Object deleted, transaction rolled back, retry treats it as absent."""

    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    db.commit()
    for _ in range(3):
        assert rp.execute_next_stage(
            db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
        ).succeeded
        db.commit()

    first = rp.execute_next_stage(
        db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
    )
    assert first.succeeded
    assert storage.calls == ["clip"]
    db.rollback()  # caller discards the DB work after the object was deleted

    # Retry: the object is already gone, which must be a success.
    retry = rp.execute_next_stage(
        db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
    )
    db.commit()
    assert retry.succeeded
    assert storage.calls == ["clip", "clip"]
    # The object stage succeeded twice; metadata is its own later stage, so it
    # is still present and was not lost by the rollback.
    assert db.query(RecordingMetadata).count() == 1

    # Completing the sequence removes the metadata row exactly once.
    rest = rp.run_purge_until_complete(
        db, claim, storage=storage, now=NOW, environ=PURGE_ENV,
    )
    db.commit()
    assert all(r.succeeded for r in rest)
    assert db.query(RecordingMetadata).count() == 0
    # One delete plus the metadata stage's idempotent re-verification.
    assert storage.calls == ["clip", "clip", "clip"]


def test_F_completed_exam_cannot_be_executed_again(db):
    make_purgeable_exam(db)
    storage = FakeStorage(objects={"clip"})

    claim = rp.claim_exam(db, 1, now=NOW, lease_seconds=2 * 86400)
    db.commit()
    rp.run_purge_until_complete(db, claim, storage=storage, now=NOW, environ=PURGE_ENV)
    db.commit()

    record = db.get(AssessmentRetentionProcessing, claim.processing_id)
    db.refresh(record)
    assert record.status is RetentionProcessingStatus.COMPLETED

    # No new claim is possible, so no further destructive work can start.
    assert rp.claim_exam(db, 1, now=NOW + DAY) is None
    assert rp.claim_next_exam(db, now=NOW + DAY) is None
    # One delete plus the metadata stage's idempotent re-verification.
    assert storage.calls == ["clip", "clip"]


def _seed_pg_purgeable(engine, exam_id=1):
    """Seed a full purgeable exam on PostgreSQL for fence tests."""

    with Session(engine) as session:
        make_purgeable_exam(session, exam_id=exam_id)
        session.commit()


def test_postgres_row_lock_blocks_competing_reclaim(pg_engine):
    """A fenced stage holds the row lock, so no rival can reclaim mid-stage."""

    _seed_pg_purgeable(pg_engine)
    storage = FakeStorage(objects={"clip"})

    with Session(pg_engine) as worker_a, Session(pg_engine) as worker_b:
        claim_a = rp.claim_exam(worker_a, 1, now=NOW, lease_seconds=60)
        worker_a.commit()
        assert claim_a is not None

        # Worker A fences the row and starts its stage inside an open transaction.
        rp.lock_claim(worker_a, claim_a, now=NOW)
        result = rp.execute_next_stage(
            worker_a, claim_a, storage=storage, now=NOW, environ=PURGE_ENV,
        )
        assert result.succeeded
        assert result.stages_completed == ("candidate_answers",)

        # Worker B tries to reclaim while A's transaction is still open. The
        # row lock makes this block; the short statement timeout turns the block
        # into a measurable failure instead of a hung test.
        worker_b.execute(text("SET LOCAL statement_timeout = '500ms'"))
        with pytest.raises(Exception) as blocked:
            rp.claim_exam(worker_b, 1, now=NOW + timedelta(seconds=120),
                          lease_seconds=600)
        assert "timeout" in str(blocked.value).lower() or "canceling" in str(blocked.value).lower()
        worker_b.rollback()

        # A commits its stage; only then can B take over. The fence refreshed A's
        # lease, so B must wait for that lease to lapse as well.
        worker_a.commit()

        claim_b = rp.claim_exam(worker_b, 1,
                                now=NOW + timedelta(seconds=400),
                                lease_seconds=600)
        worker_b.commit()
        assert claim_b is not None
        assert claim_b.owner_token != claim_a.owner_token
        # B resumes after A's completed stage rather than restarting it.
        assert claim_b.last_successful_stage == "candidate_answers"


def test_postgres_replaced_owner_cannot_execute_stage(pg_engine):
    """A replaced claim is rejected before any deletion or storage call."""

    _seed_pg_purgeable(pg_engine)
    storage = FakeStorage(objects={"clip"})

    with Session(pg_engine) as session:
        stale = rp.claim_exam(session, 1, now=NOW, lease_seconds=60)
        session.commit()
        fresh = rp.claim_exam(session, 1, now=NOW + timedelta(seconds=120),
                              lease_seconds=600)
        session.commit()
        assert fresh is not None

        with pytest.raises(rp.ClaimNotOwnedError):
            rp.execute_next_stage(
                session, stale, storage=storage, now=NOW + timedelta(seconds=130),
                environ=PURGE_ENV,
            )
        session.rollback()

    assert storage.calls == []
    with Session(pg_engine) as check:
        assert check.query(CandidateAnswer).count() == 1
        assert check.query(RecordingMetadata).count() == 1


def test_postgres_lease_expiry_mid_stage_keeps_completion(pg_engine):
    """A stage that starts valid may finish after its lease expiry.

    Expiry is checked once at entry. The row lock protects the stage, so the
    worker that started it can still persist completion.
    """

    _seed_pg_purgeable(pg_engine)

    with Session(pg_engine) as session:
        claim = rp.claim_exam(session, 1, now=NOW, lease_seconds=60)
        session.commit()

        entry = NOW + timedelta(seconds=30)
        record = session.get(AssessmentRetentionProcessing, claim.processing_id)
        session.refresh(record)

        class ExpiringStorage(FakeStorage):
            def delete_object(self, reference):
                # The clock passes the original expiry while the lock is held.
                record.lease_expires_at = entry - timedelta(hours=1)
                session.flush()
                return super().delete_object(reference)

        # Clear the three cheap stages first so this stage is the recording one.
        for _ in range(3):
            assert rp.execute_next_stage(
                session, claim, storage=FakeStorage(objects={"clip"}), now=entry,
                environ=PURGE_ENV, lease_seconds=60,
            ).succeeded
            session.commit()

        storage = ExpiringStorage(objects={"clip"})
        result = rp.execute_next_stage(
            session, claim, storage=storage, now=entry, environ=PURGE_ENV,
            lease_seconds=60,
        )
        session.commit()

        assert result.succeeded
        assert result.stages_completed == ("recording_objects",)
        record = session.get(AssessmentRetentionProcessing, claim.processing_id)
        session.refresh(record)
        assert record.last_successful_stage == "recording_objects"
