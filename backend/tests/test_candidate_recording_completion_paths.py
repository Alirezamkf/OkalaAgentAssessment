"""Recording finalization on the two assessment completion paths.

The browser stops each MediaRecorder, waits for its last ``dataavailable``
event, waits for every queued chunk upload, and only then calls
``POST /api/v1/candidates/recording-finalize``. Those steps happen while the
attempt is still ``In Progress``. The candidate's submission is a separate
request that ends the attempt.

These tests pin that order against the real routes: the finalize call must be
accepted while the attempt is still live, and the submission that follows must
not depend on it.
"""

from __future__ import annotations

import io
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
    AttemptEvent,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    InvitationStatus,
    RecordingMetadata,
    User,
)
from app.models.recording_metadata import RecordingStatus
from app.services import (
    candidate_assessment_submission,
    candidate_reentry,
    invitation_validation,
    recording_interruption,
    recording_session,
)
from app.services.attempt_question_ordering import ensure_question_order
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

NOW = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

SESSION_ENDPOINT = "/api/v1/candidates/recording-session"
CHUNK_ENDPOINT = "/api/v1/candidates/recording-chunk"
FINALIZE_ENDPOINT = "/api/v1/candidates/recording-finalize"
SUBMISSION_ENDPOINT = "/api/v1/candidates/submission"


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
    monkeypatch.setattr(candidate_reentry, "_utc_now", lambda: NOW)
    monkeypatch.setattr(recording_interruption, "_utc_now", lambda: NOW)
    monkeypatch.setattr(candidate_assessment_submission, "_utc_now", lambda: NOW)
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _isolated_chunk_storage(tmp_path, monkeypatch):
    """Keep chunk files out of the repository and per-test."""

    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    yield


def seed(db, *, attempt_status=AttemptStatus.IN_PROGRESS):
    hr = User(
        id=1, username="hr", password_hash="hash", first_name="Test",
        last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        id=1, name="API Test Exam", status=ExamStatus.PUBLISHED, duration_minutes=25,
        available_from=NOW - DAY, available_until=NOW + DAY,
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
        identity_verified_at=NOW - timedelta(minutes=10),
    )
    db.add(invitation)
    db.flush()
    attempt = AssessmentAttempt(
        id=1, exam_id=exam.id, candidate_id=candidate.id,
        exam_invitation_id=invitation.id, status=attempt_status,
        started_at=NOW - timedelta(minutes=5),
        deadline_at=NOW + timedelta(minutes=20),
        current_question_position=1,
    )
    db.add(attempt)
    db.add(CandidateConsent(
        exam_invitation_id=invitation.id,
        accepted_at=NOW - timedelta(minutes=9),
        consent_text_version=1,
    ))
    db.flush()

    # The submission path counts unanswered questions over the attempt's own
    # question snapshot, so the snapshot has to exist and be ordered by the same
    # service production uses.
    for index in range(2):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10,
        )
        db.add(question)
        db.flush()
        for option_index in range(2):
            db.add(ExamQuestionOption(
                exam_question_id=question.id,
                exam_invitation_id=invitation.id,
                text=f"Option {option_index + 1}",
                position=option_index + 1,
                is_correct=option_index == 0,
            ))
        db.flush()
    ensure_question_order(db, attempt.id)
    db.commit()
    return {"attempt": attempt, "token": raw_token}


def start_sources(client, token, session_id):
    """Take both sources to Recording through the public API."""

    for source in ("webcam", "screen"):
        assert client.post(
            SESSION_ENDPOINT,
            json={"token": token, "session_id": str(session_id), "source": source},
        ).status_code == 200
        assert client.post(
            SESSION_ENDPOINT,
            json={
                "token": token, "session_id": str(session_id),
                "source": source, "status": "Starting",
            },
        ).status_code == 200
        assert client.post(
            SESSION_ENDPOINT,
            json={
                "token": token, "session_id": str(session_id),
                "source": source, "status": "Recording", "media_type": "video/webm",
            },
        ).status_code == 200


def upload_chunk(client, token, session_id, source, index, payload=b"\x1a\x45\xdf\xa3webm-bytes"):
    return client.post(
        CHUNK_ENDPOINT,
        data={
            "token": token,
            "session_id": str(session_id),
            "session_generation": "1",
            "source": source,
            "chunk_index": str(index),
        },
        files={"media": (f"{source}-{index}.webm", io.BytesIO(payload), "video/webm")},
    )


def finalize(client, token, session_id, source, generation=1):
    return client.post(
        FINALIZE_ENDPOINT,
        data={
            "token": token,
            "session_id": str(session_id),
            "session_generation": str(generation),
            "source": source,
        },
    )


def submit(client, token, session_id, generation=1):
    return client.post(
        SUBMISSION_ENDPOINT,
        json={
            "token": token,
            "session_id": str(session_id),
            "session_generation": generation,
        },
    )


def statuses(db):
    db.expire_all()
    return {
        row.source: row.status
        for row in db.scalars(select(RecordingMetadata)).all()
    }


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_finalize_is_accepted_while_the_attempt_is_still_in_progress(client, db, source):
    """The browser finalizes before it submits, so this must succeed."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, source, 0).status_code == 200

    response = finalize(client, seeded["token"], session_id, source)

    assert response.status_code == 200, response.text
    assert statuses(db)[source] is RecordingStatus.COMPLETED


def test_submission_after_finalizing_both_sources_still_completes(client, db):
    """Finalizing both sources must not block the candidate's submission."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    for source in ("webcam", "screen"):
        assert upload_chunk(client, seeded["token"], session_id, source, 0).status_code == 200
        assert finalize(client, seeded["token"], session_id, source).status_code == 200

    response = submit(client, seeded["token"], session_id)

    assert response.status_code == 200, response.text
    db.expire_all()
    assert db.get(AssessmentAttempt, 1).status is AttemptStatus.SUBMITTED


def test_finalize_after_submission_is_refused_but_submission_survived(client, db):
    """A late finalize is refused; the submission itself is unaffected."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)

    assert submit(client, seeded["token"], session_id).status_code == 200
    response = finalize(client, seeded["token"], session_id, "webcam")

    assert response.status_code == 409
    assert statuses(db)["webcam"] is RecordingStatus.FAILED


def test_chunk_upload_after_submission_is_refused(client, db):
    """The last chunk cannot land once the attempt is Submitted.

    This is why the browser has to stop, flush, and finalize its recorders
    before it submits: after submission both the chunk endpoint and the
    finalize endpoint refuse the request, so a chunk still in flight at submit
    time is lost.
    """

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, "webcam", 0).status_code == 200

    assert submit(client, seeded["token"], session_id).status_code == 200
    response = upload_chunk(client, seeded["token"], session_id, "webcam", 1)

    assert response.status_code == 409

def test_repeat_finalize_before_submission_is_idempotent(client, db):
    """A retried finalize for an already-completed source is answered idempotently."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, "webcam", 0).status_code == 200

    first = finalize(client, seeded["token"], session_id, "webcam")
    second = finalize(client, seeded["token"], session_id, "webcam")

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json() == {"completed": True, "status": "Completed"}
    assert statuses(db)["webcam"] is RecordingStatus.COMPLETED


def test_finalize_one_source_leaves_the_other_recording(client, db):
    """Webcam and screen finalize independently."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, "webcam", 0).status_code == 200

    assert finalize(client, seeded["token"], session_id, "webcam").status_code == 200

    assert statuses(db) == {
        "webcam": RecordingStatus.COMPLETED,
        "screen": RecordingStatus.RECORDING,
    }


def test_stale_generation_cannot_finalize(client, db):
    """A revoked or superseded session generation cannot finalize a recording."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)

    response = finalize(client, seeded["token"], session_id, "webcam", generation=99)

    assert response.status_code == 409
    assert statuses(db)["webcam"] is RecordingStatus.RECORDING


def test_other_browser_cannot_finalize(client, db):
    """A second browser presenting its own session id cannot finalize."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)

    response = finalize(client, seeded["token"], uuid4(), "webcam")

    assert response.status_code == 409
    assert statuses(db)["webcam"] is RecordingStatus.RECORDING


def test_finalize_after_a_source_never_uploaded_a_chunk_is_refused(client, db):
    """A source without a stored media file must never be marked Completed."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)

    response = finalize(client, seeded["token"], session_id, "webcam")

    assert response.status_code == 409
    assert statuses(db) == {"webcam": RecordingStatus.RECORDING, "screen": RecordingStatus.RECORDING}

def test_submission_at_the_exact_deadline_is_refused(client, db):
    """An In Progress attempt past its deadline cannot be submitted by the candidate.

    The browser timer reaches zero at the server deadline, so the automatic
    completion path submits at or after it. This pins what the Backend does
    with that request.
    """

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, "webcam", 0).status_code == 200
    assert finalize(client, seeded["token"], session_id, "webcam").status_code == 200

    # Move the attempt past its deadline, as the timer reaching zero implies.
    attempt = db.get(AssessmentAttempt, 1)
    attempt.deadline_at = NOW - timedelta(seconds=1)
    db.commit()

    response = submit(client, seeded["token"], session_id)

    assert response.status_code == 409

def test_finalize_on_a_failed_source_is_still_refused(client, db):
    """Idempotency covers Completed only; a Failed source stays refused."""

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)

    # Move webcam to Failed through the allowed Recording -> Failed transition.
    from app.schemas.recording_session import RecordingSource
    from app.services.recording_session import transition_source
    transition_source(db, 1, RecordingSource.WEBCAM, RecordingStatus.FAILED)
    db.commit()

    response = finalize(client, seeded["token"], session_id, "webcam")

    assert response.status_code == 409
    assert statuses(db)["webcam"] is RecordingStatus.FAILED

def test_retry_after_a_failed_submission_can_finalize_again(client, db):
    """A candidate who retries after a refused submission must not be blocked.

    Finalization now runs before submission. If the submission is refused (for
    example the deadline passed), the retry calls finalize again for a source
    that is already Completed; that must be answered idempotently rather than
    reported as a recording failure.
    """

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    for source in ("webcam", "screen"):
        assert upload_chunk(client, seeded["token"], session_id, source, 0).status_code == 200
        assert finalize(client, seeded["token"], session_id, source).status_code == 200

    # First submission is refused because the deadline has passed.
    attempt = db.get(AssessmentAttempt, 1)
    attempt.deadline_at = NOW - timedelta(seconds=1)
    db.commit()
    assert submit(client, seeded["token"], session_id).status_code == 409

    # The retry finalizes again before submitting; both sources are Completed.
    for source in ("webcam", "screen"):
        assert finalize(client, seeded["token"], session_id, source).status_code == 200
    assert statuses(db) == {
        "webcam": RecordingStatus.COMPLETED,
        "screen": RecordingStatus.COMPLETED,
    }

def test_finalize_still_succeeds_after_the_deadline_has_passed(client, db):
    """The timer path finalizes after the deadline, and that must still work.

    When the browser timer reaches zero the server deadline has already passed,
    so the candidate's submission is refused. Finalization runs before
    submission, and it must still be accepted: the recording endpoints key on
    the attempt still being live, not on the clock.
    """

    seeded = seed(db)
    session_id = uuid4()
    start_sources(client, seeded["token"], session_id)
    assert upload_chunk(client, seeded["token"], session_id, "webcam", 0).status_code == 200

    attempt = db.get(AssessmentAttempt, 1)
    attempt.deadline_at = NOW - timedelta(seconds=1)
    db.commit()

    response = finalize(client, seeded["token"], session_id, "webcam")

    assert response.status_code == 200, response.text
    assert statuses(db)["webcam"] is RecordingStatus.COMPLETED
