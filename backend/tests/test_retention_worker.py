"""Focused tests for the Issue #193 retention worker.

Unit tests use in-memory SQLite and fakes. PostgreSQL concurrency behaviour is
covered by the existing opt-in disposable-database tests in
``test_retention_processing.py``; this module does not point at any development
database.
"""

from datetime import datetime, timedelta, timezone
import logging
from pathlib import Path

import pytest
import yaml
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.sqltypes import BigInteger
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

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
from app.services.retention_purge import PURGE_STAGES, PurgeStatus
from app.storage.storage_interface import (
    StorageDeleteOutcome,
    StorageDeleteResult,
    StorageUnavailableError,
)
from app.worker.config import (
    InvalidWorkerConfiguration,
    RetentionWorkerConfig,
    load_worker_config,
)
from app.worker.retention_worker import RetentionWorker, build_storage

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
PURGE_ENV = {"RETENTION_PURGE_ENABLED": "true", "RETENTION_POLICY_APPROVED": "true"}


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


@pytest.fixture
def db_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    column = AttemptEvent.__table__.c.event_metadata
    original_default = column.server_default
    option_index = next(
        (
            index
            for index in ExamQuestionOption.__table__.indexes
            if index.name == "uq_exam_question_options_one_correct"
        ),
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
    return engine


@pytest.fixture
def db(db_engine):
    with Session(db_engine) as session:
        yield session


class FakeStorage:
    def __init__(self, objects=None, failing=None):
        self.objects = set(objects or ())
        self.failing = set(failing or ())
        self.calls: list[str] = []

    def delete_object(self, reference: str) -> StorageDeleteResult:
        self.calls.append(reference)
        if reference in self.failing:
            raise StorageUnavailableError("storage unavailable")
        self.objects.discard(reference)
        return StorageDeleteResult(reference, StorageDeleteOutcome.DELETED)


def make_config(**overrides):
    values = dict(
        enabled=True,
        poll_interval_seconds=1.0,
        batch_size=10,
        lease_seconds=300,
    )
    values.update(overrides)
    return RetentionWorkerConfig(**values)


def make_worker(db_engine, *, config=None, storage=None, environ=None, sleep=None):
    return RetentionWorker(
        config=config or make_config(),
        storage=storage or FakeStorage(),
        session_factory=lambda: Session(db_engine),
        environ=PURGE_ENV if environ is None else environ,
        sleep=sleep or (lambda _seconds: None),
    )


def make_exam(db, *, exam_id=1, available_until=None, storage_ref=None):
    hr = HRUser(
        id=exam_id,
        username=f"hr{exam_id}",
        password_hash="hash",
        first_name="Hr",
        last_name="User",
        position="Manager",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        id=exam_id,
        name=f"Exam {exam_id}",
        status=ExamStatus.CREATED,
        duration_minutes=25,
        available_from=NOW - 200 * DAY,
        available_until=available_until or NOW - 190 * DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    candidate = Candidate(
        id=exam_id,
        first_name="Sara",
        last_name="Ahmadi",
        email=f"candidate{exam_id}@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()
    invitation = ExamInvitation(
        id=exam_id,
        exam_id=exam_id,
        candidate_id=candidate.id,
        status=InvitationStatus.PENDING,
        token_hash=f"{exam_id:064x}",
        created_at=NOW - 200 * DAY,
        expires_at=NOW - 180 * DAY,
    )
    db.add(invitation)
    db.flush()
    attempt = AssessmentAttempt(
        id=exam_id,
        exam_id=exam_id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.SUBMITTED,
        deadline_at=NOW - 189 * DAY,
    )
    db.add(attempt)
    db.flush()

    question = ExamQuestion(
        id=exam_id,
        exam_id=exam_id,
        text="Question text must never be logged",
        score=1,
        image_reference="images/question.png",
    )
    db.add(question)
    db.flush()
    option = ExamQuestionOption(
        id=exam_id,
        exam_question_id=question.id,
        text="Secret answer option",
        is_correct=True,
        position=1,
    )
    db.add(option)
    db.flush()
    db.add(
        ExamInvitationQuestion(
            id=exam_id,
            exam_invitation_id=invitation.id,
            exam_question_id=question.id,
            exam_id=exam_id,
        )
    )
    db.add(
        AttemptQuestionOrder(
            id=exam_id,
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=question.id,
            position=1,
        )
    )
    db.add(
        CandidateAnswer(
            id=exam_id,
            attempt_id=attempt.id,
            exam_question_id=question.id,
            selected_option_id=option.id,
            submitted_at=NOW - 189 * DAY,
        )
    )
    db.add(
        AttemptEvent(
            id=exam_id,
            attempt_id=attempt.id,
            event_type=AttemptEventType.TAB_HIDDEN,
            occurred_at=NOW - 189 * DAY,
            event_metadata={},
        )
    )
    if storage_ref:
        db.add(
            RecordingMetadata(
                id=exam_id,
                attempt_id=attempt.id,
                source="webcam",
                status=RecordingStatus.COMPLETED,
                storage_reference=storage_ref,
            )
        )
    db.add(
        CandidateConsent(
            id=exam_id,
            exam_invitation_id=invitation.id,
            accepted_at=NOW - 190 * DAY,
            consent_text_version=1,
        )
    )
    db.commit()
    return exam


# --- Configuration -----------------------------------------------------------


def test_config_defaults_are_disabled_and_valid():
    config = load_worker_config({})
    assert config.enabled is False
    assert config.poll_interval_seconds == 60.0
    assert config.batch_size == 10
    assert config.lease_seconds == 300


def test_config_uses_supplied_mapping_not_global_environment(monkeypatch):
    monkeypatch.setenv("RETENTION_WORKER_ENABLED", "true")
    monkeypatch.setenv("RETENTION_WORKER_BATCH_SIZE", "999")
    config = load_worker_config({})
    assert config.enabled is False
    assert config.batch_size == 10
    assert config.purge_allowed is False
    assert config.allows_destructive_processing is False

    explicit = load_worker_config(
        {
            "RETENTION_WORKER_ENABLED": "true",
            "RETENTION_WORKER_BATCH_SIZE": "4",
            **PURGE_ENV,
        }
    )
    assert explicit.batch_size == 4
    assert explicit.purge_allowed is True
    assert explicit.allows_destructive_processing is True


class FactoryStorage:
    """Module-level storage factory target for the dotted-path test."""

    def delete_object(self, reference):
        return StorageDeleteResult(reference, StorageDeleteOutcome.ALREADY_ABSENT)


def test_build_storage_uses_supplied_mapping():
    storage = build_storage(
        {"RETENTION_STORAGE_FACTORY": "test_retention_worker.FactoryStorage"}
    )
    assert isinstance(storage, FactoryStorage)


def test_config_accepts_explicit_valid_values():
    config = load_worker_config(
        {
            "RETENTION_WORKER_ENABLED": "true",
            "RETENTION_WORKER_POLL_INTERVAL_SECONDS": "5",
            "RETENTION_WORKER_BATCH_SIZE": "3",
            "RETENTION_WORKER_LEASE_SECONDS": "120",
            **PURGE_ENV,
        }
    )
    assert config.enabled is True
    assert config.poll_interval_seconds == 5.0
    assert config.batch_size == 3
    assert config.lease_seconds == 120


@pytest.mark.parametrize(
    "env",
    [
        {"RETENTION_WORKER_ENABLED": "maybe"},
        {"RETENTION_WORKER_POLL_INTERVAL_SECONDS": "0"},
        {"RETENTION_WORKER_BATCH_SIZE": "-1"},
        {"RETENTION_WORKER_LEASE_SECONDS": "abc"},
        {"RETENTION_WORKER_ENABLED": "true"},
    ],
)
def test_invalid_configuration_fails_closed(env):
    with pytest.raises(InvalidWorkerConfiguration):
        load_worker_config(env)


# --- Disabled mode -----------------------------------------------------------


def test_disabled_worker_does_not_discover_claim_or_purge(db_engine, monkeypatch):
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine, config=make_config(enabled=False))
    calls = []
    monkeypatch.setattr(
        "app.worker.retention_worker.find_eligible_exams",
        lambda *args, **kwargs: calls.append("discover"),
    )
    monkeypatch.setattr(
        "app.worker.retention_worker.claim_exam",
        lambda *args, **kwargs: calls.append("claim"),
    )
    monkeypatch.setattr(
        "app.worker.retention_worker.execute_next_stage",
        lambda *args, **kwargs: calls.append("purge"),
    )

    assert worker.poll_once() == ()
    assert calls == []


def test_disabled_worker_run_exits_without_sleeping(db_engine):
    sleeps = []
    worker = make_worker(
        db_engine, config=make_config(enabled=False), sleep=sleeps.append
    )
    worker.run()
    assert sleeps == []


def test_disabled_worker_main_exits_zero_without_polling(monkeypatch):
    from app.worker import retention_worker as module

    monkeypatch.setattr(module.logging, "basicConfig", lambda **kwargs: None)
    polls = []
    monkeypatch.setattr(
        module.RetentionWorker, "poll_once", lambda self: polls.append("poll")
    )
    assert module.main({}) == 0
    assert polls == []


@pytest.mark.parametrize(
    "compose_file", ["docker-compose.yml", "docker-compose.prod.yml"]
)
def test_retention_worker_compose_restart_policy_is_no(compose_file):
    path = Path(__file__).resolve().parents[2] / compose_file
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["services"]["retention-worker"]["restart"] == "no"


# --- Enabled processing ------------------------------------------------------


def test_enabled_worker_purges_and_completes(db_engine):
    storage = FakeStorage(objects={"recording-1"})
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine, storage=storage)

    outcomes = worker.poll_once()
    assert [outcome.status for outcome in outcomes if outcome] == ["Completed"]
    assert "recording-1" not in storage.objects

    with Session(db_engine) as db:
        record = db.scalar(select(AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.lease_owner is None
        assert record.last_successful_stage == PURGE_STAGES[-1]
        assert db.scalar(select(CandidateAnswer)) is None
        assert db.scalar(select(AttemptEvent)) is None
        assert db.scalar(select(RecordingMetadata)) is None
        question = db.scalar(select(ExamQuestion))
        assert question is not None
        assert question.image_reference == "images/question.png"
        assert db.scalar(select(ExamQuestionOption)) is not None
        candidate = db.scalar(select(Candidate))
        assert candidate.email != "candidate1@example.com"
        assert candidate.phone is None


def test_worker_marks_completed_only_after_final_stage(db_engine, monkeypatch):
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine)
    real_execute = worker_module_execute()

    def stop_before_final(db, claim, **kwargs):
        result = real_execute(db, claim, **kwargs)
        if result.stages_completed and result.stages_completed[-1] == PURGE_STAGES[-2]:
            worker.request_shutdown()
        return result

    monkeypatch.setattr(
        "app.worker.retention_worker.execute_next_stage", stop_before_final
    )
    outcome = worker.process_exam(1)
    assert outcome.status == "Released"
    with Session(db_engine) as db:
        record = db.scalar(select(AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.FAILED
        assert record.last_successful_stage == PURGE_STAGES[-2]


def worker_module_execute():
    from app.services.retention_processing import execute_next_stage

    return execute_next_stage


# --- Batch, polling, failure isolation ---------------------------------------


def test_batch_size_limits_claims(db_engine):
    for exam_id in (1, 2, 3, 4):
        make_exam(Session(db_engine), exam_id=exam_id)
    worker = make_worker(db_engine, config=make_config(batch_size=2))
    outcomes = worker.poll_once()
    assert len([outcome for outcome in outcomes if outcome]) == 2
    with Session(db_engine) as db:
        records = db.scalars(select(AssessmentRetentionProcessing)).all()
        assert len(records) == 2


def test_poll_loop_respects_interval_and_shutdown(db_engine):
    sleeps = []
    worker = make_worker(db_engine, config=make_config(poll_interval_seconds=7), sleep=sleeps.append)
    worker.request_shutdown()
    worker.run()
    assert sleeps == []


def test_failure_in_one_exam_does_not_stop_others(db_engine):
    for exam_id in (1, 2):
        make_exam(Session(db_engine), exam_id=exam_id, storage_ref=f"recording-{exam_id}")
    worker = make_worker(db_engine, storage=FakeStorage(failing={"recording-1"}))
    outcomes = worker.poll_once()
    assert [outcome.status for outcome in outcomes if outcome] == [
        PurgeStatus.STORAGE_FAILED.value,
        "Completed",
    ]
    with Session(db_engine) as db:
        records = db.scalars(
            select(AssessmentRetentionProcessing).order_by(
                AssessmentRetentionProcessing.exam_id
            )
        ).all()
        assert records[0].status is RetentionProcessingStatus.FAILED
        assert records[1].status is RetentionProcessingStatus.COMPLETED


def test_failed_stage_remains_retryable_and_resumes(db_engine):
    storage = FakeStorage(failing={"recording-1"})
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    first = make_worker(db_engine, storage=storage).poll_once()
    assert first[0].status == PurgeStatus.STORAGE_FAILED.value

    storage.failing.clear()
    retry = make_worker(db_engine, storage=storage).poll_once()
    assert retry[0].status == "Completed"
    with Session(db_engine) as db:
        record = db.scalar(select(AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.attempt_count == 2


def test_retry_after_storage_object_already_deleted(db_engine):
    """An absent object is a successful idempotent deletion, not a failure."""

    storage = FakeStorage(objects=set())
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine, storage=storage)

    first = worker.poll_once()
    assert first[0].status == "Completed"
    assert storage.calls == ["recording-1", "recording-1"]

    with Session(db_engine) as db:
        record = db.scalar(select(AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.COMPLETED
        assert record.last_successful_stage == PURGE_STAGES[-1]
        assert db.scalar(select(RecordingMetadata)) is None


def test_failed_stage_marker_is_not_committed_as_success(db_engine, monkeypatch):
    """A storage failure leaves the marker on the previous successful stage."""

    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine, storage=FakeStorage(failing={"recording-1"}))
    outcome = worker.poll_once()
    assert outcome[0].status == PurgeStatus.STORAGE_FAILED.value

    with Session(db_engine) as db:
        record = db.scalar(select(AssessmentRetentionProcessing))
        assert record.status is RetentionProcessingStatus.FAILED
        assert record.last_successful_stage == "attempt_events"
        assert db.scalar(select(RecordingMetadata)) is not None


def test_ownership_lost_does_not_purge(db_engine, monkeypatch):
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine)
    original = rp.lock_claim

    def reject(db, claim, **kwargs):
        if claim.exam_id == 1:
            from app.services.retention_processing import ClaimNotOwnedError

            raise ClaimNotOwnedError("stale owner")
        return original(db, claim, **kwargs)

    monkeypatch.setattr("app.worker.retention_worker.execute_next_stage", reject)
    outcome = worker.process_exam(1)
    assert outcome.status == "Ownership Lost"
    with Session(db_engine) as db:
        assert db.scalar(select(RecordingMetadata)) is not None


# --- Logging -----------------------------------------------------------------


def test_logs_do_not_contain_sensitive_data(db_engine, caplog):
    make_exam(Session(db_engine), exam_id=1, storage_ref="recording-1")
    worker = make_worker(db_engine)
    with caplog.at_level(logging.DEBUG, logger="app.worker.retention_worker"):
        worker.poll_once()
    rendered = caplog.text
    for forbidden in (
        "Sara",
        "Ahmadi",
        "candidate1@example.com",
        "+989121234567",
        "Question text must never be logged",
        "Secret answer option",
        "recording-1",
    ):
        assert forbidden not in rendered


# --- Main entry point ---------------------------------------------------------


def test_main_disabled_returns_zero(monkeypatch):
    from app.worker import retention_worker as module

    monkeypatch.setattr(module.logging, "basicConfig", lambda **kwargs: None)
    assert module.main({}) == 0


def test_main_invalid_config_returns_two(monkeypatch):
    from app.worker import retention_worker as module

    monkeypatch.setattr(module.logging, "basicConfig", lambda **kwargs: None)
    assert module.main({"RETENTION_WORKER_ENABLED": "invalid"}) == 2
