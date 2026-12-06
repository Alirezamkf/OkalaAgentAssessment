"""Issue #117 candidate recording-session API integration tests."""

import logging
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.main import app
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
    RecordingMetadata,
)
from app.models.recording_metadata import RecordingStatus
from app.services import invitation_validation, recording_session
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

ENDPOINT = "/api/v1/candidates/recording-session"
NOW = datetime(2026, 12, 6, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


@pytest.fixture
def db():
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

    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture
def client(db, monkeypatch):
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(invitation_validation, "_utc_now", lambda: NOW)
    monkeypatch.setattr(recording_session, "_utc_now", lambda: NOW)
    yield TestClient(app)
    app.dependency_overrides.clear()


def seed(
    db,
    *,
    verified=True,
    consented=True,
    attempt_status=AttemptStatus.NOT_STARTED,
    exam_status=ExamStatus.PUBLISHED,
    available_from=None,
    available_until=None,
):
    hr = HRUser(
        id=1, username="hr", password_hash="hash", first_name="Test",
        last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        id=1, name="API Test Exam", status=exam_status, duration_minutes=25,
        available_from=available_from or NOW - DAY,
        available_until=available_until or NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    candidate = Candidate(
        id=1, first_name="Sara", last_name="Ahmadi",
        email="sara@example.com", phone="+989121234567",
    )
    db.add(candidate)
    db.flush()
    raw_token = generate_invitation_token()
    invitation = ExamInvitation(
        id=1, candidate_id=candidate.id, exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.PENDING, created_at=NOW - DAY,
        expires_at=NOW + DAY,
        identity_verified_at=NOW - timedelta(minutes=10) if verified else None,
    )
    db.add(invitation)
    db.flush()
    attempt = AssessmentAttempt(
        id=1, exam_id=exam.id, candidate_id=candidate.id,
        exam_invitation_id=invitation.id, status=attempt_status,
        started_at=NOW - timedelta(minutes=5)
        if attempt_status is AttemptStatus.IN_PROGRESS else None,
        deadline_at=NOW + timedelta(minutes=20)
        if attempt_status is AttemptStatus.IN_PROGRESS else None,
        current_question_position=2
        if attempt_status is AttemptStatus.IN_PROGRESS else None,
    )
    db.add(attempt)
    if consented:
        db.add(CandidateConsent(
            exam_invitation_id=invitation.id,
            accepted_at=NOW - timedelta(minutes=9),
            consent_text_version=1,
        ))
    db.commit()
    return {"attempt": attempt, "token": raw_token}


def post(client, token, *, source="webcam", **extra):
    return client.post(
        ENDPOINT,
        json={"token": token, "session_id": str(uuid4()), "source": source, **extra},
    )


def rows(db):
    db.expire_all()
    return list(db.scalars(select(RecordingMetadata)).all())


def current_attempt(db):
    db.expire_all()
    return db.get(AssessmentAttempt, 1)


def test_initializes_one_source_as_pending_without_starting_attempt(client, db):
    seeded = seed(db)
    response = post(client, seeded["token"])
    assert response.status_code == 200
    body = response.json()
    assert body["ready"] is False
    assert body["missing_sources"] == ["screen"]
    assert body["sources"][0]["status"] == "Pending"
    assert len(rows(db)) == 1
    attempt = current_attempt(db)
    assert attempt.status is AttemptStatus.NOT_STARTED
    assert attempt.started_at is None
    assert attempt.deadline_at is None
    assert attempt.current_question_position is None


def test_repeated_initialization_is_idempotent(client, db):
    seeded = seed(db)
    assert post(client, seeded["token"]).status_code == 200
    assert post(client, seeded["token"]).status_code == 200
    assert len(rows(db)) == 1


def test_webcam_and_screen_are_independent_sources(client, db):
    seeded = seed(db)
    assert post(client, seeded["token"], source="webcam").status_code == 200
    response = post(client, seeded["token"], source="screen")
    assert response.status_code == 200
    assert {row.source for row in rows(db)} == {"webcam", "screen"}
    assert response.json()["missing_sources"] == ["webcam"] or response.json()["missing_sources"] == []


def test_approved_transitions_make_both_sources_ready(client, db):
    seeded = seed(db)
    for source in ("webcam", "screen"):
        assert post(client, seeded["token"], source=source).status_code == 200
        assert post(client, seeded["token"], source=source, status="Starting").status_code == 200
        response = post(
            client, seeded["token"], source=source,
            status="Recording", media_type="video/webm",
        )
        assert response.status_code == 200
    body = response.json()
    assert body["ready"] is True
    assert body["missing_sources"] == []
    assert all(item["started_at"] is not None for item in body["sources"])


def test_in_progress_update_preserves_attempt_status_and_clock(client, db):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    assert post(client, seeded["token"]).status_code == 200
    response = post(client, seeded["token"], status="Starting")
    assert response.status_code == 200
    attempt = current_attempt(db)
    assert attempt.status is AttemptStatus.IN_PROGRESS
    assert attempt.started_at.replace(tzinfo=timezone.utc) == NOW - timedelta(minutes=5)
    assert attempt.deadline_at.replace(tzinfo=timezone.utc) == NOW + timedelta(minutes=20)
    assert attempt.current_question_position == 2


def test_partial_source_failure_is_reported_independently(client, db):
    seeded = seed(db)
    post(client, seeded["token"], source="webcam")
    post(client, seeded["token"], source="screen")
    post(client, seeded["token"], source="webcam", status="Starting")
    response = post(client, seeded["token"], source="webcam", status="Failed")
    assert response.status_code == 200
    body = response.json()
    assert body["failed_sources"] == ["webcam"]
    assert body["ready"] is False
    assert {item["source"]: item["status"] for item in body["sources"]} == {
        "webcam": "Failed", "screen": "Pending"
    }


def test_invalid_token_is_refused_generically_without_writes(client, db):
    seed(db)
    secret = generate_invitation_token()
    response = post(client, secret)
    assert response.status_code == 409
    assert response.json()["detail"] == "Recording session is not available for this invitation"
    assert secret not in response.text
    assert rows(db) == []


def test_malformed_token_is_rejected_without_echo(client, db):
    seed(db)
    response = post(client, "not a valid token")
    assert response.status_code == 400
    assert "not a valid token" not in response.text
    assert rows(db) == []


@pytest.mark.parametrize("verified,consented", [(False, True), (True, False)])
def test_identity_and_consent_are_required(client, db, verified, consented):
    seeded = seed(db, verified=verified, consented=consented)
    response = post(client, seeded["token"])
    assert response.status_code == 409
    assert rows(db) == []


@pytest.mark.parametrize(
    "terminal",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempts_are_rejected(client, db, terminal):
    seeded = seed(db, attempt_status=terminal)
    response = post(client, seeded["token"])
    assert response.status_code == 409
    assert rows(db) == []


def test_not_yet_active_invitation_is_rejected(client, db):
    seeded = seed(db, available_from=NOW + timedelta(minutes=1))
    assert post(client, seeded["token"]).status_code == 409
    assert rows(db) == []


def test_expired_exam_window_is_rejected(client, db):
    seeded = seed(db, available_until=NOW - timedelta(minutes=1))
    assert post(client, seeded["token"]).status_code == 409
    assert rows(db) == []


def test_cancelled_exam_is_rejected(client, db):
    seeded = seed(db, exam_status=ExamStatus.CANCELLED)
    assert post(client, seeded["token"]).status_code == 409
    assert rows(db) == []


def test_invalid_transition_is_rejected_without_mutation(client, db):
    seeded = seed(db)
    post(client, seeded["token"])
    response = post(client, seeded["token"], status="Recording")
    assert response.status_code == 409
    assert rows(db)[0].status is RecordingStatus.PENDING


def test_transition_requires_prior_initialization(client, db):
    seeded = seed(db)
    response = post(client, seeded["token"], status="Starting")
    assert response.status_code == 409
    assert rows(db) == []


def test_invalid_media_type_is_rejected_without_status_change(client, db):
    seeded = seed(db)
    post(client, seeded["token"])
    post(client, seeded["token"], status="Starting")
    response = post(
        client, seeded["token"], status="Recording",
        media_type="/private/recordings/candidate.webm",
    )
    assert response.status_code == 400
    assert rows(db)[0].status is RecordingStatus.STARTING


def test_initialization_rejects_metadata_without_transition(client, db):
    seeded = seed(db)
    response = post(client, seeded["token"], file_size_bytes=10)
    assert response.status_code == 400
    assert rows(db) == []


def test_attempt_id_and_media_bytes_are_not_accepted(client, db):
    seeded = seed(db)
    common = {"token": seeded["token"], "session_id": str(uuid4()), "source": "webcam"}
    attempt_response = client.post(ENDPOINT, json={**common, "attempt_id": 1})
    media_response = client.post(ENDPOINT, json={**common, "video": "base64-media"})
    assert attempt_response.status_code == 422
    assert media_response.status_code == 422
    assert seeded["token"] not in attempt_response.text
    assert seeded["token"] not in media_response.text
    assert rows(db) == []


def test_response_excludes_token_attempt_candidate_and_storage_details(client, db):
    seeded = seed(db)
    response = post(client, seeded["token"])
    assert response.status_code == 200
    body = response.text.lower()
    for value in (
        seeded["token"], "token_hash", "storage_reference", "attempt_id",
        "candidate_id", "candidate_code", "sara@example.com",
    ):
        assert value.lower() not in body
    assert "session_id" in response.json()


def test_raw_token_is_not_logged(client, db, caplog):
    seeded = seed(db)
    caplog.set_level(logging.DEBUG)
    response = post(client, seeded["token"])
    assert response.status_code == 200
    assert seeded["token"] not in caplog.text


def test_recording_transitions_never_change_attempt_lifecycle_fields(client, db):
    seeded = seed(db)
    before = current_attempt(db)
    before_values = (before.status, before.started_at, before.deadline_at, before.current_question_position)
    post(client, seeded["token"])
    post(client, seeded["token"], status="Starting")
    post(client, seeded["token"], status="Failed")
    after = current_attempt(db)
    assert (after.status, after.started_at, after.deadline_at, after.current_question_position) == before_values
