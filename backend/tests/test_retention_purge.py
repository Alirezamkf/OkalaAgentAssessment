"""Focused tests for the Issue #191 retention purge service.

All database tests use an isolated in-memory SQLite database with foreign-key
enforcement. No development or production database is used. Storage is a fake
in-memory implementation of the ObjectStorage protocol.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select, text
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
    HRDecision,
    HRUser,
    InvitationStatus,
    RecordingMetadata,
    RetentionProcessingStatus,
)
from app.models.recording_metadata import RecordingStatus
from app.services import retention_purge as purge
from app.storage.storage_interface import (
    ObjectStorage,
    StorageDeleteOutcome,
    StorageDeleteResult,
    StorageUnavailableError,
    validate_storage_reference,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
# Controlled test configuration. This is only the environment mapping read by
# load_purge_policy; it is not a caller-supplied approval object.
APPROVED_ENV = {
    purge.PURGE_ENABLED_ENV: "true",
    purge.PURGE_POLICY_APPROVED_ENV: "true",
}
DISABLED_ENV = {}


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


class FakeStorage:
    """In-memory ObjectStorage double that records calls and can fail per key."""

    def __init__(self, objects=(), failing=()):
        self.objects = set(objects)
        self.failing = set(failing)
        self.calls = []

    def delete_object(self, reference: str) -> StorageDeleteResult:
        self.calls.append(reference)
        if reference in self.failing:
            raise StorageUnavailableError("storage temporarily unavailable")
        if reference in self.objects:
            self.objects.discard(reference)
            return StorageDeleteResult(reference, StorageDeleteOutcome.DELETED)
        return StorageDeleteResult(reference, StorageDeleteOutcome.ALREADY_ABSENT)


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
    available_until: datetime,
    name: str | None = None,
) -> Exam:
    exam = Exam(
        id=exam_id,
        name=name or f"Exam {exam_id}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=available_until - 200 * DAY,
        available_until=available_until,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_candidate(db, *, candidate_id, first_name="Sara", last_name="Ahmadi", email=None, phone=None):
    candidate = Candidate(
        id=candidate_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone=phone,
    )
    db.add(candidate)
    db.flush()
    return candidate


def make_invitation(db, *, invitation_id, candidate_id, exam_id, status=InvitationStatus.ACCEPTED):
    invitation = ExamInvitation(
        id=invitation_id,
        candidate_id=candidate_id,
        exam_id=exam_id,
        token_hash=f"{invitation_id:064x}",
        status=status,
        created_at=NOW - 150 * DAY,
        expires_at=NOW - 100 * DAY,
    )
    db.add(invitation)
    db.flush()
    return invitation


def make_attempt(db, *, attempt_id, exam_id, candidate_id, invitation_id,
                 status=AttemptStatus.SUBMITTED, official_score=None, max_score=None,
                 hr_decision=HRDecision.UNSET, hr_decided_by_id=None):
    decided_at = None
    if hr_decision is not HRDecision.UNSET:
        assert hr_decided_by_id is not None, "A decided attempt needs a deciding HR user"
        decided_at = NOW - 148 * DAY
    attempt = AssessmentAttempt(
        id=attempt_id,
        exam_id=exam_id,
        candidate_id=candidate_id,
        exam_invitation_id=invitation_id,
        status=status,
        deadline_at=NOW - 100 * DAY,
        started_at=NOW - 150 * DAY,
        completed_at=NOW - 149 * DAY,
        official_score=official_score,
        max_score=max_score,
        hr_decision=hr_decision,
        hr_decided_by_id=hr_decided_by_id,
        hr_decision_updated_at=decided_at,
    )
    db.add(attempt)
    db.flush()
    return attempt


def make_question_and_option(db, *, exam_id, question_id, option_id, image=None):
    question = ExamQuestion(
        id=question_id,
        exam_id=exam_id,
        text=f"Question {question_id}",
        score=10,
        image_reference=image,
    )
    db.add(question)
    db.flush()
    option = ExamQuestionOption(
        id=option_id,
        exam_question_id=question_id,
        text="Option",
        is_correct=True,
        position=1,
    )
    db.add(option)
    db.flush()
    return question, option


def make_full_attempt(db, *, exam_id, candidate_id, invitation_id, attempt_id,
                      question_id, option_id, storage_ref=None, available_until=None):
    """Create an attempt with one answer, order row, event, recording, consent."""

    make_invitation(db, invitation_id=invitation_id, candidate_id=candidate_id, exam_id=exam_id)
    make_attempt(db, attempt_id=attempt_id, exam_id=exam_id,
                 candidate_id=candidate_id, invitation_id=invitation_id)
    make_question_and_option(db, exam_id=exam_id, question_id=question_id,
                             option_id=option_id, image=f"images/{question_id}.png")
    db.flush()
    db.add(ExamInvitationQuestion(
        id=invitation_id, exam_invitation_id=invitation_id,
        exam_question_id=question_id, exam_id=exam_id,
    ))
    db.flush()
    db.add(AttemptQuestionOrder(
        id=attempt_id, attempt_id=attempt_id, exam_invitation_id=invitation_id,
        exam_question_id=question_id, position=1,
    ))
    db.add(CandidateAnswer(
        id=attempt_id, attempt_id=attempt_id, exam_question_id=question_id,
        selected_option_id=option_id, submitted_at=NOW - 149 * DAY,
    ))
    db.add(AttemptEvent(
        id=attempt_id, attempt_id=attempt_id, event_type=AttemptEventType.TAB_HIDDEN,
        occurred_at=NOW - 149 * DAY, event_metadata={},
    ))
    db.add(RecordingMetadata(
        id=attempt_id, attempt_id=attempt_id, source="webcam",
        status=RecordingStatus.COMPLETED, storage_reference=storage_ref,
    ))
    db.add(CandidateConsent(id=invitation_id, exam_invitation_id=invitation_id,
                            accepted_at=NOW - 150 * DAY,
                            consent_text_version=1))
    db.flush()


def assert_is_object_storage(storage):
    assert isinstance(storage, ObjectStorage)


# --- Policy safeguard -------------------------------------------------------

def test_purge_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("RETENTION_PURGE_ENABLED", raising=False)
    monkeypatch.delenv("RETENTION_POLICY_APPROVED", raising=False)
    policy = purge.load_purge_policy()
    assert policy.enabled is False
    assert policy.policy_approved is False
    assert policy.allows_purge is False


@pytest.mark.parametrize(
    "enabled,approved,expected",
    [
        ("true", "true", True),
        ("true", None, False),
        (None, "true", False),
        ("false", "true", False),
        ("true", "0", False),
        ("", "true", False),
        ("garbage", "true", False),
        ("true", "garbage", False),
        ("TRUE", "yes", True),
    ],
)
def test_purge_policy_requires_both_flags(enabled, approved, expected):
    """Both flags must be truthy; missing/empty/malformed values fail closed."""

    environ = {}
    if enabled is not None:
        environ[purge.PURGE_ENABLED_ENV] = enabled
    if approved is not None:
        environ[purge.PURGE_POLICY_APPROVED_ENV] = approved
    assert purge.load_purge_policy(environ).allows_purge is expected


def test_policy_disabled_result_makes_no_changes(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    db.commit()
    storage = FakeStorage()

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW,
        environ=DISABLED_ENV,
    )
    assert result.status is purge.PurgeStatus.POLICY_DISABLED
    assert result.retryable is False
    assert storage.calls == []
    assert db.query(Candidate).count() == 0


# --- Storage contract -------------------------------------------------------

def test_fake_storage_is_an_object_storage():
    assert_is_object_storage(FakeStorage())


def test_storage_delete_is_idempotent():
    storage = FakeStorage(objects={"clip"})
    first = storage.delete_object("clip")
    second = storage.delete_object("clip")
    assert first.outcome is StorageDeleteOutcome.DELETED
    assert second.outcome is StorageDeleteOutcome.ALREADY_ABSENT
    assert first.succeeded and second.succeeded


def test_validate_storage_reference_rejects_blank_and_non_string():
    with pytest.raises(ValueError):
        validate_storage_reference("   ")
    with pytest.raises(ValueError):
        validate_storage_reference(None)
    assert validate_storage_reference("  key  ") == "key"


# --- Eligibility gating -----------------------------------------------------

def test_eligible_exam_is_purged(db):
    hr = make_hr(db)
    exam = make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    candidate = make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="recordings/1/webcam")
    db.commit()
    storage = FakeStorage(objects={"recordings/1/webcam"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert result.status is purge.PurgeStatus.PURGED
    assert storage.calls == ["recordings/1/webcam"]
    assert db.query(CandidateAnswer).count() == 0
    assert db.query(AttemptQuestionOrder).count() == 0
    assert db.query(AttemptEvent).count() == 0
    assert db.query(RecordingMetadata).count() == 0
    assert db.query(CandidateConsent).count() == 0
    assert candidate.first_name == "Deleted"
    assert candidate.last_name == "Deleted"
    assert candidate.email is None


def test_ineligible_exam_is_rejected_without_deletion(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 10 * DAY)
    make_candidate(db, candidate_id=1)
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()
    storage = FakeStorage(objects={"clip"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.REJECTED
    assert "not eligible" in result.reason
    assert storage.calls == []
    assert db.query(CandidateAnswer).count() == 1
    assert db.query(RecordingMetadata).count() == 1


def test_missing_exam_is_rejected(db):
    result = purge.purge_exam_data(
        db, 999, storage=FakeStorage(), now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.REJECTED
    assert result.reason == "Exam not found"


def test_already_completed_exam_is_not_purged(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.add(AssessmentRetentionProcessing(
        exam_id=1, status=RetentionProcessingStatus.COMPLETED,
        attempt_count=1, processing_started_at=NOW - 3 * DAY,
        processing_completed_at=NOW - 2 * DAY,
    ))
    db.commit()
    storage = FakeStorage(objects={"clip"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.REJECTED
    assert "Already Processed" in result.reason
    assert db.query(CandidateAnswer).count() == 1


def test_persisted_invalid_timestamp_is_rejected_safely(db):
    """A persisted corrupt available_until is rejected without any changes."""

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()
    # The column is NOT NULL and typed as a datetime, so normal assignment
    # cannot store an unusable value. Use a test-only raw UPDATE to simulate
    # corrupt persisted data without weakening production validation.
    db.execute(text("UPDATE exams SET available_until = 'invalid' WHERE id = 1"))
    db.commit()

    storage = FakeStorage(objects={"clip"})
    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.REJECTED
    assert "indeterminate" in result.reason
    assert storage.calls == []
    db.expire_all()
    assert db.get(Candidate, 1).email == "sara@example.com"
    assert db.get(AssessmentAttempt, 1) is not None
    assert db.get(ExamInvitation, 1) is not None
    assert db.query(CandidateAnswer).count() == 1
    assert db.query(AttemptQuestionOrder).count() == 1
    assert db.query(AttemptEvent).count() == 1
    assert db.query(RecordingMetadata).count() == 1
    assert db.query(CandidateConsent).count() == 1


# --- Scope and preservation -------------------------------------------------

def test_only_target_exam_records_are_deleted(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_exam(db, hr, exam_id=2, available_until=NOW - 200 * DAY, name="Exam 2")
    make_candidate(db, candidate_id=1, email="one@example.com")
    make_candidate(db, candidate_id=2, email="two@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip-1")
    make_full_attempt(db, exam_id=2, candidate_id=2, invitation_id=2, attempt_id=2,
                      question_id=2, option_id=2, storage_ref="clip-2")
    db.commit()
    storage = FakeStorage(objects={"clip-1", "clip-2"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert storage.calls == ["clip-1"]
    assert db.query(CandidateAnswer).count() == 1
    assert db.query(AttemptQuestionOrder).count() == 1
    assert db.query(AttemptEvent).count() == 1
    assert db.query(RecordingMetadata).count() == 1
    assert db.query(CandidateConsent).count() == 1
    assert db.get(Candidate, 2).email == "two@example.com"


def test_minimal_attempt_fields_and_relationships_are_preserved(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_invitation(db, invitation_id=1, candidate_id=1, exam_id=1)
    make_attempt(db, attempt_id=1, exam_id=1, candidate_id=1, invitation_id=1,
                 status=AttemptStatus.SUBMITTED, official_score="18.50",
                 max_score="20.00", hr_decision=HRDecision.ACCEPTED,
                 hr_decided_by_id=1)
    make_question_and_option(db, exam_id=1, question_id=1, option_id=1)
    db.commit()

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    db.expire_all()
    attempt = db.get(AssessmentAttempt, 1)
    assert attempt.id == 1
    assert attempt.status is AttemptStatus.SUBMITTED
    assert str(attempt.official_score) == "18.50"
    assert str(attempt.max_score) == "20.00"
    assert attempt.hr_decision is HRDecision.ACCEPTED
    assert attempt.exam_invitation_id == 1
    assert db.get(ExamInvitation, 1) is not None


def test_questions_options_images_and_templates_are_preserved(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    question = db.get(ExamQuestion, 1)
    assert question.text == "Question 1"
    assert question.image_reference == "images/1.png"
    assert db.get(ExamQuestionOption, 1).is_correct is True
    assert db.get(ExamInvitation, 1) is not None
    assert db.get(Exam, 1) is not None


def test_processing_record_is_not_modified(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.add(AssessmentRetentionProcessing(
        exam_id=1, status=RetentionProcessingStatus.PENDING,
        attempt_count=0,
    ))
    db.commit()
    before = db.get(AssessmentRetentionProcessing, 1)

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    db.expire_all()
    after = db.get(AssessmentRetentionProcessing, 1)
    assert after.status == before.status
    assert after.attempt_count == before.attempt_count
    assert after.last_successful_stage is None


# --- Storage failures and retry --------------------------------------------

def test_storage_failure_keeps_metadata_and_is_retryable(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="bad-clip")
    db.commit()
    storage = FakeStorage(objects={"bad-clip"}, failing={"bad-clip"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.STORAGE_FAILED
    assert result.retryable is True
    assert len(result.storage_failures) == 1
    assert result.storage_failures[0].reference == "bad-clip"
    assert db.query(RecordingMetadata).count() == 1
    assert db.get(Candidate, 1).email == "sara@example.com"
    assert db.query(CandidateAnswer).count() == 0


def test_partial_storage_failure_keeps_failed_metadata_only(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_invitation(db, invitation_id=1, candidate_id=1, exam_id=1)
    make_attempt(db, attempt_id=1, exam_id=1, candidate_id=1, invitation_id=1)
    db.add(RecordingMetadata(id=1, attempt_id=1, source="webcam",
                             status=RecordingStatus.COMPLETED, storage_reference="ok-clip"))
    db.add(RecordingMetadata(id=2, attempt_id=1, source="screen",
                             status=RecordingStatus.COMPLETED, storage_reference="bad-clip"))
    db.commit()
    storage = FakeStorage(objects={"ok-clip", "bad-clip"}, failing={"bad-clip"})

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.status is purge.PurgeStatus.STORAGE_FAILED
    assert set(storage.calls) == {"ok-clip", "bad-clip"}
    remaining = db.scalars(select(RecordingMetadata.storage_reference)).all()
    assert remaining == ["bad-clip"]
    assert result.deletion_counts["recording_metadata"] == 1


def test_missing_storage_object_is_idempotent_success(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1)
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="already-gone")
    db.commit()
    storage = FakeStorage(objects=set())

    result = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert storage.calls == ["already-gone"]
    assert db.query(RecordingMetadata).count() == 0


def test_repeated_purge_is_safe(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()
    storage = FakeStorage(objects={"clip"})

    first = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    db.commit()
    # A second invocation is safe: all deletes are no-ops and the already
    # anonymized candidate is not re-anonymized. #191 writes no processing
    # state, so eligibility alone still permits the call; #192 will own that.
    second = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert first.succeeded and second.succeeded
    assert second.deletion_counts["candidate_answers"] == 0
    assert db.query(CandidateAnswer).count() == 0
    # No metadata row remains on the second run, so there is no reference to
    # delete again. The object itself was already removed on the first run.
    assert storage.calls == ["clip"]


def test_rollback_then_retry_is_safe(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()
    storage = FakeStorage(objects={"clip"})

    first = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert first.succeeded
    db.rollback()  # caller discards DB changes after the object was deleted

    retry = purge.purge_exam_data(
        db, 1, storage=storage, now=NOW, environ=APPROVED_ENV
    )
    assert retry.succeeded
    assert storage.calls == ["clip", "clip"]
    assert db.query(RecordingMetadata).count() == 0


# --- Candidate anonymization safety ----------------------------------------

def test_candidate_anonymized_when_no_other_exam_requires_identity(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com", phone="+989121234567")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert result.candidate_anonymized == (1,)
    db.expire_all()
    candidate = db.get(Candidate, 1)
    assert candidate.id == 1
    assert candidate.first_name == "Deleted"
    assert candidate.last_name == "Deleted"
    assert candidate.email is None
    assert candidate.phone is None
    assert db.query(Candidate).count() == 1


def test_identity_preserved_when_other_exam_not_yet_eligible(db):
    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY, name="Exam 1")
    make_exam(db, hr, exam_id=2, available_until=NOW - 10 * DAY, name="Exam 2")
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    make_invitation(db, invitation_id=2, candidate_id=1, exam_id=2)
    db.commit()

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert result.candidates_preserved == (1,)
    db.expire_all()
    candidate = db.get(Candidate, 1)
    assert candidate.first_name == "Sara"
    assert candidate.email == "sara@example.com"


def test_identity_preserved_when_other_exam_has_missing_invalid_timestamp(db):
    """Missing/invalid retention data on another exam fails closed."""

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY, name="Exam 1")
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    make_exam(db, hr, exam_id=2, available_until=NOW - 10 * DAY, name="Exam 2")
    make_invitation(db, invitation_id=2, candidate_id=1, exam_id=2)
    db.commit()
    # Simulate corrupt/invalid retention data on the other exam. The column is
    # NOT NULL, so bypass the ORM to store an unusable non-datetime value.
    db.execute(text("UPDATE exams SET available_until = 'invalid' WHERE id = 2"))
    db.commit()

    result = purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    assert result.succeeded
    assert result.candidates_preserved == (1,)
    db.expire_all()
    assert db.get(Candidate, 1).email == "sara@example.com"


def test_anonymized_candidate_is_not_reused_as_identity_match(db):
    from app.services.candidate_identity import (
        get_or_create_candidate,
        is_anonymized_candidate,
    )

    hr = make_hr(db)
    make_exam(db, hr, exam_id=1, available_until=NOW - 200 * DAY)
    make_candidate(db, candidate_id=1, email="sara@example.com")
    make_full_attempt(db, exam_id=1, candidate_id=1, invitation_id=1, attempt_id=1,
                      question_id=1, option_id=1, storage_ref="clip")
    db.commit()

    purge.purge_exam_data(
        db, 1, storage=FakeStorage(objects={"clip"}), now=NOW, environ=APPROVED_ENV
    )
    db.commit()
    candidate = db.get(Candidate, 1)
    assert is_anonymized_candidate(candidate)

    replacement = get_or_create_candidate(
        db, first_name="Sara", last_name="Ahmadi", email="sara@example.com"
    )
    assert replacement.id != candidate.id
