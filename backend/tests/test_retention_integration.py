"""Issue #194 integration tests for the complete retention workflow.

These tests use a real PostgreSQL database and real SQLAlchemy persistence.
They never derive a database URL from application configuration or ``.env``:
``RETENTION_TEST_POSTGRES_URL`` must be set by an operator to a disposable,
test-only database. The URL must name a database whose name marks it as a test
database, and the fixture refuses to drop or create schema in anything else.

Recording storage is the only boundary replaced with a controlled in-memory
implementation; it is an ``ObjectStorage`` and records actual object mutations
so tests can assert storage outcomes alongside persisted rows.

The suite skips with an explicit reason when PostgreSQL is unavailable. Passing
these tests validates the configured 90-day technical behavior only; DD-14
remains an assumption requiring business approval.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import threading
from typing import Any, Callable
import uuid

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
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
from app.services import retention_processing as rp
from app.services.retention_eligibility import (
    DEFAULT_RETENTION_DAYS,
    find_eligible_exams,
)
from app.services.retention_purge import PURGE_STAGES, PurgeStatus
from app.storage.storage_interface import (
    StorageDeleteOutcome,
    StorageDeleteResult,
    StorageUnavailableError,
)
from app.worker.config import RetentionWorkerConfig
from app.worker.retention_worker import RetentionWorker

PG_URL_ENV = "RETENTION_TEST_POSTGRES_URL"
TEST_DB_MARKERS = ("test", "tmp", "temp", "disposable")

NOW = datetime.now(timezone.utc)
DAY = timedelta(days=1)
DEADLINE = NOW - DEFAULT_RETENTION_DAYS * DAY
PURGE_ENV = {"RETENTION_PURGE_ENABLED": "true", "RETENTION_POLICY_APPROVED": "true"}
WORKER_ENV = {
    **PURGE_ENV,
    "RETENTION_WORKER_ENABLED": "true",
    "RETENTION_WORKER_BATCH_SIZE": "10",
    "RETENTION_WORKER_LEASE_SECONDS": "300",
    "RETENTION_WORKER_POLL_INTERVAL_SECONDS": "60",
}


def _disposable_postgres_url() -> str | None:
    """Return the operator-supplied disposable URL, or None.

    A name check is a safety gate, not proof of disposability. The operator is
    responsible for pointing this variable at a throwaway database; the suite
    never falls back to a development or production connection.
    """

    raw = os.environ.get(PG_URL_ENV)
    if not raw:
        return None
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = raw.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not any(marker in database for marker in TEST_DB_MARKERS):
        pytest.skip(
            f"{PG_URL_ENV} database name does not identify a disposable test database; "
            "refusing to create or drop schema"
        )
    return raw


def _test_engine() -> Engine:
    url = _disposable_postgres_url()
    if not url:
        pytest.skip(
            f"{PG_URL_ENV} is not set; PostgreSQL integration tests were not run"
        )
    engine = create_engine(url, pool_pre_ping=True)
    try:
        with engine.begin() as connection:
            connection.execute(text("SELECT 1"))
    except Exception as exc:  # pragma: no cover - environment dependent
        engine.dispose()
        pytest.skip(f"PostgreSQL test database unreachable: {type(exc).__name__}")
    return engine


def _create_test_schema(engine: Engine, schema: str) -> None:
    """Create all tables inside one private schema.

    The schema is selected with a connection-local ``search_path`` rather than
    by mutating ``Base.metadata``. All model tables have ``schema=None``, so
    unqualified DDL lands in this schema. This keeps the shared metadata global
    untouched, which is what makes the fixture safe if tests are ever threaded
    or run with a plugin that shares one process across tests.
    """

    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        Base.metadata.create_all(connection)


def _drop_test_schema(engine: Engine, schema: str) -> None:
    """Drop only this test's schema; never touch another schema or database."""

    with engine.begin() as connection:
        connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
        Base.metadata.drop_all(connection)
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))


@pytest.fixture
def pg_engine():
    engine = _test_engine()
    schema = f"retention_it_{uuid.uuid4().hex[:12]}"
    _create_test_schema(engine, schema)
    try:
        yield engine, schema
    finally:
        _drop_test_schema(engine, schema)
        engine.dispose()


@pytest.fixture
def db(pg_engine):
    engine, schema = pg_engine
    with Session(engine) as session:
        session.execute(text(f'SET search_path TO "{schema}", public'))
        session.commit()
        try:
            yield session
        finally:
            session.close()


class ControlledStorage:
    """In-memory ObjectStorage with real deletion outcomes and failure control."""

    def __init__(self, objects: set[str] | None = None, failing: set[str] | None = None):
        self.objects = set(objects or ())
        self.failing = set(failing or ())
        self.calls: list[str] = []

    def delete_object(self, reference: str) -> StorageDeleteResult:
        self.calls.append(reference)
        if reference in self.failing:
            raise StorageUnavailableError(f"controlled storage failure for {reference}")
        if reference in self.objects:
            self.objects.discard(reference)
            return StorageDeleteResult(reference, StorageDeleteOutcome.DELETED)
        return StorageDeleteResult(reference, StorageDeleteOutcome.ALREADY_ABSENT)


def seed_exam(
    db: Session,
    *,
    exam_id: int,
    candidate_id: int,
    available_until: datetime,
    storage_ref: str = "",
    with_attempt: bool = True,
    hr_id: int = 1,
) -> None:
    """Insert one exam with all records the retention workflow touches."""

    # Worker-driven tests use the worker's real clock; fixture timestamps must
    # stay relative to it so eligibility is deterministic without mocking time.
    reference_now = NOW
    if db.get(HRUser, hr_id) is None:
        db.add(
            HRUser(
                id=hr_id,
                username=f"hr{hr_id}",
                password_hash="hash",
                first_name="Hr",
                last_name="User",
                position="Manager",
            )
        )
        db.flush()

    db.add(
        Exam(
            id=exam_id,
            name=f"Integration Exam {exam_id}",
            status=ExamStatus.CREATED,
            duration_minutes=25,
            available_from=available_until - 10 * DAY,
            available_until=available_until,
            created_by_hr_user_id=hr_id,
        )
    )
    db.flush()
    if not with_attempt:
        rp.ensure_processing_record(db, exam_id)
        db.flush()
        return

    if db.get(Candidate, candidate_id) is None:
        db.add(
            Candidate(
                id=candidate_id,
                first_name=f"First{candidate_id}",
                last_name=f"Last{candidate_id}",
                email=f"candidate{candidate_id}@example.com",
                phone=f"+989120000{candidate_id:04d}",
            )
        )
        db.flush()
    invitation_id = exam_id * 10
    attempt_id = exam_id * 10
    question_id = exam_id * 10
    db.add(
        ExamInvitation(
            id=invitation_id,
            exam_id=exam_id,
            candidate_id=candidate_id,
            status=InvitationStatus.PENDING,
            token_hash=f"{invitation_id:064x}",
            created_at=available_until - 10 * DAY,
            # A long-expired invitation must not influence eligibility.
            expires_at=reference_now - 365 * DAY,
        )
    )
    db.flush()
    db.add(
        AssessmentAttempt(
            id=attempt_id,
            exam_id=exam_id,
            candidate_id=candidate_id,
            exam_invitation_id=invitation_id,
            status=AttemptStatus.SUBMITTED,
            deadline_at=reference_now - 365 * DAY,
            started_at=reference_now - 365 * DAY,
            completed_at=reference_now - 365 * DAY,
            official_score=7,
            max_score=10,
            hr_decision=HRDecision.ACCEPTED,
            hr_decided_by_id=hr_id,
            hr_decision_updated_at=reference_now - 300 * DAY,
        )
    )
    db.flush()
    db.add(
        ExamQuestion(
            id=question_id,
            exam_id=exam_id,
            text=f"Reusable question {exam_id}",
            score=10,
            image_reference=f"images/question-{exam_id}.png",
        )
    )
    db.flush()
    db.add(
        ExamQuestionOption(
            id=question_id,
            exam_question_id=question_id,
            text="Reusable option",
            is_correct=True,
            position=1,
        )
    )
    db.add(
        ExamInvitationQuestion(
            id=question_id,
            exam_invitation_id=invitation_id,
            exam_question_id=question_id,
            exam_id=exam_id,
        )
    )
    db.flush()
    db.add(
        AttemptQuestionOrder(
            id=question_id,
            attempt_id=attempt_id,
            exam_invitation_id=invitation_id,
            exam_question_id=question_id,
            position=1,
        )
    )
    db.add(
        CandidateAnswer(
            id=question_id,
            attempt_id=attempt_id,
            exam_question_id=question_id,
            selected_option_id=question_id,
            submitted_at=reference_now - 365 * DAY,
        )
    )
    db.add(
        AttemptEvent(
            id=question_id,
            attempt_id=attempt_id,
            event_type=AttemptEventType.TAB_HIDDEN,
            occurred_at=reference_now - 365 * DAY,
            event_metadata={},
        )
    )
    if storage_ref:
        db.add(
            RecordingMetadata(
                id=question_id,
                attempt_id=attempt_id,
                source="webcam",
                status=RecordingStatus.COMPLETED,
                storage_reference=storage_ref,
            )
        )
    db.add(
        CandidateConsent(
            id=question_id,
            exam_invitation_id=invitation_id,
            accepted_at=available_until - DAY,
            consent_text_version=1,
        )
    )
    db.flush()
    rp.ensure_processing_record(db, exam_id)
    db.flush()


def _session_factory(engine: Engine, schema: str) -> Callable[[], Session]:
    def factory() -> Session:
        session = Session(engine)
        session.execute(text(f'SET search_path TO "{schema}", public'))
        session.commit()
        return session

    return factory


@contextmanager
def _schema_session(engine: Engine, schema: str):
    with _session_factory(engine, schema)() as session:
        yield session


def make_worker(
    engine: Engine, schema: str, storage: ControlledStorage, **overrides: Any
) -> RetentionWorker:
    config = RetentionWorkerConfig(
        enabled=True,
        poll_interval_seconds=60.0,
        batch_size=10,
        lease_seconds=300,
        purge_allowed=True,
        **overrides,
    )
    return RetentionWorker(
        config=config,
        storage=storage,
        session_factory=_session_factory(engine, schema),
        environ=WORKER_ENV,
    )


def assert_attempt_preserved(db: Session, attempt_id: int) -> None:
    from app.models import AssessmentAttempt

    attempt = db.get(AssessmentAttempt, attempt_id)
    assert attempt is not None, f"attempt {attempt_id} was deleted"
    assert attempt.status.value == "Submitted"
    assert attempt.official_score == 7
    assert attempt.max_score == 10
    assert attempt.hr_decision is HRDecision.ACCEPTED

# --- A. Eligibility boundary --------------------------------------------------


def test_eligibility_boundary_uses_only_available_until(db):
    from app.models import AssessmentAttempt, Candidate, Exam

    seed_exam(db, exam_id=1, candidate_id=1, available_until=DEADLINE - DAY)
    seed_exam(db, exam_id=2, candidate_id=2, available_until=DEADLINE)
    seed_exam(db, exam_id=3, candidate_id=3, available_until=DEADLINE + DAY)

    # classify_retention_eligibility uses current >= available_until + 90 days,
    # so the exam exactly at the deadline is eligible.
    eligible = find_eligible_exams(db, now=NOW, batch_size=10)
    assert [item.exam_id for item in eligible] == [1, 2]

    # Unrelated timestamps are deliberately ancient on all three exams; they
    # cannot move an exam across the available_until boundary.
    for exam_id in (1, 2, 3):
        exam = db.get(Exam, exam_id)
        assert exam.available_until == (
            DEADLINE - DAY if exam_id == 1 else DEADLINE if exam_id == 2 else DEADLINE + DAY
        )
        assert db.scalars(
            select(AssessmentAttempt).where(AssessmentAttempt.exam_id == exam_id)
        ).one().completed_at == NOW - 365 * DAY
        assert db.scalar(select(Candidate).where(Candidate.id == exam_id)) is not None


# --- B/C/E. Complete worker execution, deletion, preservation ----------------


def test_worker_end_to_end_deletes_personal_data_and_preserves_assessment_records(pg_engine):
    engine, schema = pg_engine
    storage = ControlledStorage(objects={"recording-1"})
    with _schema_session(engine, schema) as db:
        seed_exam(db, exam_id=1, candidate_id=1, available_until=NOW - DEFAULT_RETENTION_DAYS * DAY - DAY,
                  storage_ref="recording-1")
        db.commit()

    worker = make_worker(engine, schema, storage)
    outcomes = worker.poll_once()

    assert [outcome.status for outcome in outcomes if outcome] == ["Completed"]
    assert storage.objects == set(), "controlled recording object was not deleted"

    with _schema_session(engine, schema) as db:
        from app.models import (
            AssessmentAttempt,
            AttemptEvent,
            Candidate,
            CandidateAnswer,
            CandidateConsent,
            ExamQuestion,
            ExamQuestionOption,
            RecordingMetadata,
        )

        record = db.scalar(select(rp.AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.last_successful_stage == PURGE_STAGES[-1]
        assert record.lease_owner is None
        assert db.scalar(select(CandidateAnswer)) is None
        assert db.scalar(select(AttemptEvent)) is None
        assert db.scalar(select(RecordingMetadata)) is None
        assert db.scalar(select(CandidateConsent)) is None
        question = db.scalar(select(ExamQuestion))
        assert question.text == "Reusable question 1"
        assert question.image_reference == "images/question-1.png"
        assert db.scalar(select(ExamQuestionOption)).text == "Reusable option"
        candidate = db.scalar(select(Candidate))
        assert candidate.first_name == "Deleted" and candidate.last_name == "Deleted"
        assert candidate.email is None and candidate.phone is None
        assert_attempt_preserved(db, 10)
        # Retained attempt no longer exposes candidate identity.
        assert candidate.first_name == "Deleted"


# --- D/F. Candidate across exams and isolation --------------------------------


def test_candidate_identity_preserved_while_another_exam_requires_it(pg_engine, db):
    seed_exam(db, exam_id=1, candidate_id=1, available_until=NOW - DEFAULT_RETENTION_DAYS * DAY - DAY,
              storage_ref="recording-1")
    seed_exam(db, exam_id=2, candidate_id=1, available_until=NOW + DAY,
              storage_ref="recording-2")
    db.commit()

    engine, schema = pg_engine
    storage = ControlledStorage(objects={"recording-1", "recording-2"})
    worker = make_worker(engine, schema, storage)
    outcome = worker.process_exam(1)
    assert outcome is not None and outcome.status == "Completed"

    # The expired exam's recording object was deleted; the other exam's was not.
    assert "recording-1" not in storage.objects
    assert "recording-2" in storage.objects
    assert "recording-2" not in storage.calls

    from app.models import (
        AssessmentAttempt,
        AttemptEvent,
        Candidate,
        CandidateAnswer,
        CandidateConsent,
        Exam,
        ExamQuestion,
        RecordingMetadata,
    )

    db.expire_all()
    candidate = db.get(Candidate, 1)
    assert candidate.id == 1
    assert candidate.first_name == "First1"
    assert candidate.email == "candidate1@example.com"
    assert candidate.phone == "+9891200000001"

    other_exam = db.get(Exam, 2)
    assert other_exam is not None
    assert other_exam.available_until == NOW + DAY

    other_question = db.get(ExamQuestion, 20)
    assert other_question is not None
    assert other_question.text == "Reusable question 2"
    assert other_question.image_reference == "images/question-2.png"

    other_attempt = db.get(AssessmentAttempt, 20)
    assert other_attempt is not None
    assert other_attempt.status is AttemptStatus.SUBMITTED
    assert other_attempt.official_score == 7
    assert other_attempt.max_score == 10
    assert other_attempt.hr_decision is HRDecision.ACCEPTED

    assert db.get(CandidateAnswer, 20) is not None
    assert db.get(AttemptEvent, 20) is not None
    assert db.get(CandidateConsent, 20) is not None
    other_recording = db.get(RecordingMetadata, 20)
    assert other_recording is not None
    assert other_recording.storage_reference == "recording-2"


# --- G. Partial failures and recovery -----------------------------------------


def test_storage_failure_then_retry_resumes_from_last_successful_stage(pg_engine):
    engine, schema = pg_engine
    storage = ControlledStorage(objects={"recording-1"}, failing={"recording-1"})
    with _schema_session(engine, schema) as db:
        seed_exam(db, exam_id=1, candidate_id=1, available_until=NOW - DEFAULT_RETENTION_DAYS * DAY - DAY,
                  storage_ref="recording-1")
        db.commit()

    first = make_worker(engine, schema, storage).poll_once()
    assert first[0].status == PurgeStatus.STORAGE_FAILED.value

    with _schema_session(engine, schema) as db:
        record = db.scalar(select(rp.AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.FAILED
        assert record.last_successful_stage == "attempt_events"
        assert db.scalar(select(RecordingMetadata)) is not None

    storage.failing.clear()
    retry = make_worker(engine, schema, storage).poll_once()
    assert retry[0].status == "Completed"
    with _schema_session(engine, schema) as db:
        record = db.scalar(select(rp.AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.attempt_count == 2
        assert db.scalar(select(RecordingMetadata)) is None
        assert_attempt_preserved(db, 10)


# --- H. Concurrent workers ----------------------------------------------------


def test_two_workers_cannot_process_the_same_exam(pg_engine):
    engine, schema = pg_engine
    with _schema_session(engine, schema) as db:
        seed_exam(db, exam_id=1, candidate_id=1, available_until=NOW - DEFAULT_RETENTION_DAYS * DAY - DAY,
                  storage_ref="recording-1")
        db.commit()

    barrier = threading.Barrier(2)

    def run_one() -> str:
        barrier.wait(timeout=10)  # deterministic synchronization, no sleeps
        storage = ControlledStorage(objects={"recording-1"})
        outcomes = make_worker(engine, schema, storage).poll_once()
        return outcomes[0].status if outcomes and outcomes[0] else "none"

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_one) for _ in range(2)]
        statuses = [future.result(timeout=30) for future in futures]

    assert sorted(statuses) == ["Completed", "none"], (
        f"both workers processed the exam: {statuses}"
    )
    with _schema_session(engine, schema) as db:
        record = db.scalar(select(rp.AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.attempt_count == 1


# --- I. Idempotency and retries -----------------------------------------------


def test_retry_when_storage_object_already_deleted_is_safe(pg_engine):
    engine, schema = pg_engine
    # Object is absent before the worker starts, simulating a deletion whose
    # database commit was lost. ALREADY_ABSENT is a successful outcome.
    storage = ControlledStorage(objects=set())
    with _schema_session(engine, schema) as db:
        seed_exam(db, exam_id=1, candidate_id=1, available_until=NOW - DEFAULT_RETENTION_DAYS * DAY - DAY,
                  storage_ref="recording-1")
        db.commit()

    assert make_worker(engine, schema, storage).poll_once()[0].status == "Completed"
    assert storage.calls.count("recording-1") == 2  # deletion + metadata re-verify

    # Reprocessing a completed exam is a no-op.
    assert make_worker(engine, schema, storage).poll_once() == ()
    with _schema_session(engine, schema) as db:
        record = db.scalar(select(rp.AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.attempt_count == 1
        assert_attempt_preserved(db, 10)
