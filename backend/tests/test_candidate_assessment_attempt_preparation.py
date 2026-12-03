"""Issue #110 tests for candidate assessment-attempt preparation.

SQLite proves prerequisite policy, one-time reuse, re-entry semantics, and
transaction ownership. PostgreSQL row-lock serialization is covered separately
because SQLite ignores SELECT FOR UPDATE.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.schemas.candidate_assessment_start import CandidateAssessmentStartRequest
from app.services.candidate_assessment_attempt_preparation import (
    AttemptPreparationStatus,
    prepare_candidate_assessment_attempt,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import AttemptEvent, ExamQuestionOption

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_index = next(
        (index for index in ExamQuestionOption.__table__.indexes
         if index.name == "uq_exam_question_options_one_correct"),
        None,
    )
    metadata_column.server_default = None
    if partial_index is not None:
        ExamQuestionOption.__table__.indexes.discard(partial_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        if partial_index is not None:
            ExamQuestionOption.__table__.indexes.add(partial_index)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def seed(db, *, verified=True, consent=True, exam_status=ExamStatus.PUBLISHED,
         lock_until=None, available_from=None, available_until=None):
    hr = HRUser(
        username="hr", password_hash="hash", first_name="Test",
        last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        name="Preparation Test",
        status=exam_status,
        duration_minutes=25,
        available_from=available_from or NOW - DAY,
        available_until=available_until or NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    candidate = Candidate(
        first_name="Sara", last_name="Ahmadi",
        email="sara@example.com", phone="+989121234567",
    )
    db.add_all([exam, candidate])
    db.flush()
    token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(token),
        status=InvitationStatus.PENDING,
        created_at=NOW - DAY,
        expires_at=available_until or NOW + DAY,
        identity_verified_at=NOW - timedelta(minutes=5) if verified else None,
        identity_locked_until=lock_until,
    )
    db.add(invitation)
    db.flush()
    if consent:
        db.add(CandidateConsent(
            exam_invitation_id=invitation.id,
            accepted_at=NOW - timedelta(minutes=4),
            consent_text_version=1,
        ))
    db.commit()
    return invitation, token


def prepare(db, token, at=NOW):
    return prepare_candidate_assessment_attempt(
        db,
        CandidateAssessmentStartRequest(token=token),
        now_fn=lambda: at,
    )


def attempts(db):
    return list(db.scalars(select(AssessmentAttempt)).all())


def test_prepares_one_not_started_attempt_without_start_or_deadline(db):
    invitation, token = seed(db)
    result = prepare(db, token)
    assert result.status is AttemptPreparationStatus.PREPARED
    assert result.attempt is not None
    assert result.attempt.exam_invitation_id == invitation.id
    assert result.attempt.status is AttemptStatus.NOT_STARTED
    assert result.attempt.started_at is None
    assert result.attempt.deadline_at is None
    assert len(attempts(db)) == 1
    assert db.in_transaction()


def test_reuses_existing_not_started_attempt_without_mutation(db):
    invitation, token = seed(db)
    existing = AssessmentAttempt(
        exam_id=invitation.exam_id,
        candidate_id=invitation.candidate_id,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
    )
    db.add(existing)
    db.commit()
    before = (existing.status, existing.started_at, existing.deadline_at, existing.created_at)
    result = prepare(db, token)
    assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert result.attempt.id == existing.id
    assert (existing.status, existing.started_at, existing.deadline_at, existing.created_at) == before
    assert len(attempts(db)) == 1


def test_in_progress_attempt_is_returned_unchanged_for_reentry_after_window(db):
    invitation, token = seed(db, available_until=NOW - timedelta(minutes=1))
    attempt = AssessmentAttempt(
        exam_id=invitation.exam_id,
        candidate_id=invitation.candidate_id,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=2),
        deadline_at=NOW + timedelta(minutes=23),
    )
    db.add(attempt)
    db.commit()
    before = (attempt.status, attempt.started_at, attempt.deadline_at)
    result = prepare(db, token)
    assert result.status is AttemptPreparationStatus.RESUMED
    assert result.attempt.id == attempt.id
    assert (attempt.status, attempt.started_at, attempt.deadline_at) == before
    assert len(attempts(db)) == 1


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"verified": False}, AttemptPreparationStatus.IDENTITY_NOT_VERIFIED),
        ({"consent": False}, AttemptPreparationStatus.CONSENT_NOT_ACCEPTED),
        ({"exam_status": ExamStatus.CREATED}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"lock_until": NOW + timedelta(minutes=10)}, AttemptPreparationStatus.IDENTITY_LOCKED),
        ({"available_from": NOW + timedelta(minutes=1)}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"available_until": NOW}, AttemptPreparationStatus.UNUSABLE_INVITATION),
    ],
)
def test_missing_or_unavailable_prerequisite_does_not_create_attempt(db, kwargs, expected):
    _, token = seed(db, **kwargs)
    result = prepare(db, token)
    assert result.status is expected
    assert result.attempt is None
    assert attempts(db) == []


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempt_is_never_restarted(db, status):
    invitation, token = seed(db)
    attempt = AssessmentAttempt(
        exam_id=invitation.exam_id,
        candidate_id=invitation.candidate_id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=NOW - timedelta(minutes=30),
        deadline_at=NOW - timedelta(minutes=5),
    )
    db.add(attempt)
    db.commit()
    result = prepare(db, token)
    assert result.status is AttemptPreparationStatus.TERMINAL_ATTEMPT
    assert result.attempt.id == attempt.id
    assert len(attempts(db)) == 1


def test_invalid_token_is_generic_and_creates_nothing(db):
    result = prepare(db, "A" * 43)
    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert result.attempt is None
    assert attempts(db) == []
