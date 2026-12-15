"""Issue #111 candidate start endpoint tests using isolated SQLite data."""

import logging
import os
from datetime import datetime, timedelta, timezone

# app.core.config requires DATABASE_URL at import. Use a discard port; the test
# overrides get_db with a private in-memory SQLite session before making requests.
_unused_url = "postgresql+psycopg://test:test@127.0.0.1:1/issue111_unused"
_original_database_url = os.environ.get("DATABASE_URL")
os.environ["DATABASE_URL"] = _unused_url

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, select, func  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.database.base import Base  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services import assessment_startup_orchestration as startup_service  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services.invitation_token import generate_invitation_token, hash_invitation_token  # noqa: E402
from app.services.candidate_reentry import hash_session_id  # noqa: E402

if _original_database_url is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _original_database_url

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
ENDPOINT = "/api/v1/candidates/assessment/start"
PREPARE_ENDPOINT = "/api/v1/candidates/assessment/prepare"
HEARTBEAT_ENDPOINT = "/api/v1/candidates/assessment/heartbeat"
SESSION_ID = "00000000-0000-0000-0000-000000000001"
ALLOWED_FIELDS = {"outcome", "attempt_id", "status", "started_at", "deadline_at"}
NOT_AVAILABLE = "Assessment cannot be started for this invitation"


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

    metadata_column = Base.metadata.tables["attempt_events"].c.event_metadata
    original_default = metadata_column.server_default
    options = Base.metadata.tables["exam_question_options"]
    partial_index = next(
        (index for index in options.indexes if index.name == "uq_exam_question_options_one_correct"),
        None,
    )
    metadata_column.server_default = None
    if partial_index is not None:
        options.indexes.discard(partial_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        if partial_index is not None:
            options.indexes.add(partial_index)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(startup_service, "_utc_now", lambda: NOW)
    return NOW


@pytest.fixture
def client(db, clock):
    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def seed(
    db,
    *,
    exam_status=ExamStatus.PUBLISHED,
    invitation_status=InvitationStatus.ACCEPTED,
    verified=True,
    consent=True,
    available_from=None,
    available_until=None,
    expires_at=None,
    attempt_status=None,
    deadline_at=None,
    webcam=RecordingStatus.RECORDING,
    screen=RecordingStatus.RECORDING,
):
    suffix = generate_invitation_token()[:12]
    hr = User(
        username=f"hr-{suffix}", password_hash="hash", first_name="Test",
        last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        name=f"Start API {suffix}", status=exam_status, duration_minutes=25,
        available_from=available_from or NOW - DAY,
        available_until=available_until or NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    candidate = Candidate(
        first_name="PrivateCandidateName", last_name="PrivateCandidateLast",
        email=f"private-{suffix}@example.test", phone="+989121234567",
    )
    db.add_all([exam, candidate])
    db.flush()
    token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id, exam_id=exam.id,
        token_hash=hash_invitation_token(token), status=invitation_status,
        created_at=NOW - DAY, expires_at=expires_at or NOW + DAY,
        identity_verified_at=NOW - timedelta(minutes=5) if verified else None,
    )
    db.add(invitation)
    db.flush()
    if consent:
        db.add(CandidateConsent(
            exam_invitation_id=invitation.id,
            accepted_at=NOW - timedelta(minutes=4),
            consent_text_version=1,
        ))

    question = ExamQuestion(
        exam_invitation_id=invitation.id, text="PrivateQuestionText", score=73,
        image_reference="private-image-reference",
    )
    db.add(question)
    db.flush()
    db.add_all([
        ExamQuestionOption(
            exam_invitation_id=invitation.id,
            exam_question_id=question.id, text="PrivateAnswerOption",
            position=1, is_correct=True,
        ),
        ExamQuestionOption(
            exam_invitation_id=invitation.id,
            exam_question_id=question.id, text="OtherOption",
            position=2, is_correct=False,
        ),
    ])
    db.flush()

    attempt = None
    if attempt_status is not None:
        in_progress = attempt_status is AttemptStatus.IN_PROGRESS
        attempt = AssessmentAttempt(
            exam_id=exam.id, candidate_id=candidate.id,
            exam_invitation_id=invitation.id, status=attempt_status,
            started_at=NOW - timedelta(minutes=3) if in_progress else None,
            deadline_at=deadline_at if deadline_at is not None else (NOW + timedelta(minutes=20) if in_progress else None),
            current_question_position=1 if in_progress else None,
            active_session_id_hash=hash_session_id(SESSION_ID),
            session_generation=1,
        )
        db.add(attempt)
        db.flush()
        if in_progress:
            ensure_question_order(db, attempt.id)

    if attempt is None or attempt_status is AttemptStatus.NOT_STARTED:
        attempt_id = attempt.id if attempt is not None else None
        if attempt_id is not None:
            row_attempt_id = attempt_id
        else:
            # The preparation service creates the Not Started attempt; recording
            # rows are associated after the request creates it only in helper tests
            # that pre-seed a prepared attempt.
            row_attempt_id = None
    else:
        row_attempt_id = attempt.id

    if row_attempt_id is not None:
        for source, source_status in (("webcam", webcam), ("screen", screen)):
            if source_status is not None:
                db.add(RecordingMetadata(
                    attempt_id=row_attempt_id,
                    source=source,
                    status=source_status,
                    started_at=NOW - timedelta(minutes=2) if source_status is RecordingStatus.RECORDING else None,
                ))
    db.commit()
    return {"token": token, "exam": exam, "invitation": invitation, "candidate": candidate, "attempt": attempt, "question": question}


def start(client, token):
    return client.post(
        ENDPOINT,
        json={"token": token, "session_id": SESSION_ID, "session_generation": 1},
    )


def prepare(client, token, *, session_id=SESSION_ID, session_generation=1):
    return client.post(
        PREPARE_ENDPOINT,
        json={
            "token": token,
            "session_id": session_id,
            "session_generation": session_generation,
        },
    )


def test_prepare_creates_not_started_attempt_without_recording(client, db):
    world = seed(db, attempt_status=None, webcam=None, screen=None)
    response = prepare(client, world["token"])
    assert response.status_code == 200
    assert set(response.json()) == {"attempt_id", "status"}
    assert response.json()["status"] == "Not Started"
    attempt = db.get(AssessmentAttempt, response.json()["attempt_id"])
    assert attempt.status is AttemptStatus.NOT_STARTED
    assert attempt.started_at is None
    assert attempt.deadline_at is None
    assert db.scalar(select(RecordingMetadata.id).where(RecordingMetadata.attempt_id == attempt.id)) is None


def test_prepare_is_idempotent_for_the_active_session(client, db):
    world = seed(db, attempt_status=None, webcam=None, screen=None)
    first = prepare(client, world["token"])
    second = prepare(client, world["token"])
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert db.scalar(select(func.count(AssessmentAttempt.id)).where(
        AssessmentAttempt.exam_invitation_id == world["invitation"].id
    )) == 1


def test_prepare_does_not_implicitly_take_over(client, db):
    world = seed(db, attempt_status=None, webcam=None, screen=None)
    assert prepare(client, world["token"]).status_code == 200
    response = prepare(
        client,
        world["token"],
        session_id="00000000-0000-0000-0000-000000000002",
    )
    assert response.status_code == 409


@pytest.mark.parametrize("kwargs", [{"verified": False}, {"consent": False}])
def test_prepare_requires_identity_and_consent(client, db, kwargs):
    world = seed(db, attempt_status=None, webcam=None, screen=None, **kwargs)
    assert prepare(client, world["token"]).status_code == 409


def test_prepare_rejects_missing_session_metadata(client, db):
    world = seed(db, attempt_status=None, webcam=None, screen=None)
    response = client.post(PREPARE_ENDPOINT, json={"token": world["token"]})
    assert response.status_code == 422


def test_valid_candidate_starts_and_response_contains_only_approved_fields(client, db):
    world = seed(db, attempt_status=AttemptStatus.NOT_STARTED)
    response = start(client, world["token"])
    assert response.status_code == 200
    body = response.json()
    assert set(body) == ALLOWED_FIELDS
    assert body["outcome"] == "Started"
    assert body["status"] == "In Progress"
    assert body["attempt_id"] > 0
    assert body["started_at"] == NOW.isoformat().replace("+00:00", "Z") or body["started_at"].startswith(NOW.isoformat()[:19])
    assert body["deadline_at"]
    assert world["token"] not in response.text
    for private_value in (
        "PrivateCandidateName", "PrivateCandidateLast", "private-", "PrivateQuestionText",
        "PrivateAnswerOption", "private-image-reference", "official_score", "max_score",
    ):
        assert private_value not in response.text
    attempt = db.scalar(select(AssessmentAttempt).where(AssessmentAttempt.exam_invitation_id == world["invitation"].id))
    assert attempt.status is AttemptStatus.IN_PROGRESS
    assert attempt.started_at is not None and attempt.deadline_at is not None


def test_heartbeat_renews_only_the_session_lease(client, db):
    world = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    deadline = world["attempt"].deadline_at
    response = client.post(
        HEARTBEAT_ENDPOINT,
        json={"token": world["token"], "session_id": SESSION_ID, "session_generation": 1},
    )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"lease_expires_at", "interaction_permitted"}
    assert body["interaction_permitted"] is True
    assert body["lease_expires_at"]
    assert not {"candidate", "attempt", "question", "answer", "recording", "score"} & set(body)
    attempt = db.scalar(select(AssessmentAttempt).where(
        AssessmentAttempt.exam_invitation_id == world["invitation"].id
    ))
    assert attempt.deadline_at == deadline


def test_heartbeat_records_server_timed_internet_disconnect_and_restore(client, db, monkeypatch):
    world = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    deadline = world["attempt"].deadline_at
    clock = [NOW]
    monkeypatch.setattr(startup_service, "_utc_now", lambda: clock[0])

    payload = {
        "token": world["token"],
        "session_id": SESSION_ID,
        "session_generation": 1,
    }
    first = client.post(HEARTBEAT_ENDPOINT, json=payload)
    assert first.status_code == 200
    assert db.scalar(select(func.count()).select_from(AttemptEvent).where(
        AttemptEvent.attempt_id == world["attempt"].id,
        AttemptEvent.event_type.in_([
            AttemptEventType.NETWORK_DISCONNECTED,
            AttemptEventType.NETWORK_RESTORED,
        ]),
    )) == 0

    # A heartbeat after the 45-second grace period proves a missed connection.
    clock[0] = NOW + timedelta(seconds=50)
    restored = client.post(HEARTBEAT_ENDPOINT, json=payload)
    assert restored.status_code == 200
    events = db.scalars(
        select(AttemptEvent)
        .where(AttemptEvent.attempt_id == world["attempt"].id)
        .where(AttemptEvent.event_type.in_([
            AttemptEventType.NETWORK_DISCONNECTED,
            AttemptEventType.NETWORK_RESTORED,
        ]))
        .order_by(AttemptEvent.occurred_at)
    ).all()
    assert [event.event_type for event in events] == [
        AttemptEventType.NETWORK_DISCONNECTED,
        AttemptEventType.NETWORK_RESTORED,
    ]
    # SQLite drops timezone metadata when reading DateTime values.
    assert events[0].occurred_at.replace(tzinfo=timezone.utc) == NOW + timedelta(seconds=45)
    assert events[1].occurred_at.replace(tzinfo=timezone.utc) == NOW + timedelta(seconds=50)
    assert events[0].event_metadata == events[1].event_metadata == {"source": "internet"}
    db.refresh(world["attempt"])
    assert world["attempt"].deadline_at == deadline
    assert world["attempt"].status is AttemptStatus.IN_PROGRESS


def test_heartbeat_cannot_renew_an_expired_attempt(client, db):
    world = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW - timedelta(seconds=1),
    )
    previous_lease = world["attempt"].session_lease_expires_at

    response = client.post(
        HEARTBEAT_ENDPOINT,
        json={"token": world["token"], "session_id": SESSION_ID, "session_generation": 1},
    )

    assert response.status_code == 409
    db.refresh(world["attempt"])
    assert world["attempt"].status is AttemptStatus.IN_PROGRESS
    assert world["attempt"].session_lease_expires_at == previous_lease


def test_eligible_in_progress_reentry_preserves_original_clock_after_invitation_window(client, db):
    world = seed(
        db,
        available_until=NOW - timedelta(hours=1),
        expires_at=NOW - timedelta(hours=1),
        attempt_status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW + timedelta(minutes=7),
        webcam=None,
        screen=None,
    )
    old_started = world["attempt"].started_at
    old_deadline = world["attempt"].deadline_at
    response = start(client, world["token"])
    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "Resumed"
    assert body["attempt_id"] == world["attempt"].id
    assert body["started_at"].startswith(old_started.isoformat()[:19])
    assert body["deadline_at"].startswith(old_deadline.isoformat()[:19])
    db.refresh(world["attempt"])
    assert world["attempt"].started_at == old_started
    assert world["attempt"].deadline_at == old_deadline


def test_repeated_start_reuses_the_same_attempt_and_original_clock(client, db):
    world = seed(db, attempt_status=AttemptStatus.NOT_STARTED)
    first = start(client, world["token"])
    second = start(client, world["token"])
    assert first.status_code == second.status_code == 200
    first_body, second_body = first.json(), second.json()
    assert first_body["outcome"] == "Started"
    assert second_body["outcome"] == "Resumed"
    assert second_body["attempt_id"] == first_body["attempt_id"]
    assert second_body["started_at"] == first_body["started_at"]
    assert second_body["deadline_at"] == first_body["deadline_at"]
    assert db.scalar(select(func.count()).select_from(AssessmentAttempt)) == 1


@pytest.mark.parametrize("attempt_status", [
    AttemptStatus.SUBMITTED, AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED,
])
def test_terminal_attempts_cannot_be_restarted(client, db, attempt_status):
    world = seed(db, attempt_status=attempt_status)
    response = start(client, world["token"])
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    db.refresh(world["attempt"])
    assert world["attempt"].status is attempt_status
    assert world["token"] not in response.text


@pytest.mark.parametrize("world_kwargs", [
    {"expires_at": NOW - timedelta(seconds=1)},
    {"available_from": NOW + timedelta(seconds=1)},
    {"invitation_status": InvitationStatus.CANCELLED},
    {"exam_status": ExamStatus.CANCELLED},
])
def test_unusable_invitations_are_rejected_without_creating_attempt(client, db, world_kwargs):
    world = seed(db, **world_kwargs)
    response = start(client, world["token"])
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    assert db.scalar(select(func.count()).select_from(AssessmentAttempt)) == 0
    assert world["token"] not in response.text


def test_unknown_invitation_is_rejected_uniformly(client, db):
    token = generate_invitation_token()
    response = start(client, token)
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    assert token not in response.text
    assert db.scalar(select(func.count()).select_from(AssessmentAttempt)) == 0


@pytest.mark.parametrize("verified,consent", [(False, True), (True, False)])
def test_identity_and_consent_gates_prevent_attempt_creation(client, db, verified, consent):
    world = seed(db, verified=verified, consent=consent)
    response = start(client, world["token"])
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    assert db.scalar(select(func.count()).select_from(AssessmentAttempt)) == 0
    assert world["token"] not in response.text


def test_expired_in_progress_attempt_is_not_reentered(client, db):
    world = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW - timedelta(seconds=1),
        webcam=None,
        screen=None,
    )
    response = start(client, world["token"])
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    db.refresh(world["attempt"])
    assert world["attempt"].status is AttemptStatus.IN_PROGRESS
    stored_deadline = world["attempt"].deadline_at
    if stored_deadline.tzinfo is None:
        stored_deadline = stored_deadline.replace(tzinfo=timezone.utc)
    assert stored_deadline < NOW


def test_recording_readiness_failure_is_generic_and_keeps_attempt_not_started(client, db):
    world = seed(
        db,
        attempt_status=AttemptStatus.NOT_STARTED,
        webcam=RecordingStatus.PENDING,
        screen=RecordingStatus.RECORDING,
    )
    response = start(client, world["token"])
    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE}
    attempt = db.scalar(select(AssessmentAttempt).where(AssessmentAttempt.exam_invitation_id == world["invitation"].id))
    assert attempt.status is AttemptStatus.NOT_STARTED
    assert attempt.started_at is None and attempt.deadline_at is None
    assert "webcam" not in response.text.lower()


def test_malformed_token_gets_fixed_error_without_echo(client, db):
    raw = "bad token secret"
    response = start(client, raw)
    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid assessment start request"}
    assert raw not in response.text


def test_extra_fields_are_rejected_without_echoing_bearer_token(client, db):
    world = seed(db)
    response = client.post(
        ENDPOINT,
        json={
            "token": world["token"],
            "session_id": SESSION_ID,
            "session_generation": 1,
            "attempt_id": 7,
        },
    )
    assert response.status_code == 422
    assert world["token"] not in response.text
    assert db.scalar(select(func.count()).select_from(AssessmentAttempt)) == 0


def test_raw_tokens_never_appear_in_success_or_refusal_logs(client, db, caplog):
    good = seed(db, attempt_status=AttemptStatus.NOT_STARTED)
    unknown = generate_invitation_token()
    with caplog.at_level(logging.DEBUG):
        success = start(client, good["token"])
        refusal = start(client, unknown)
    assert success.status_code == 200 and refusal.status_code == 409
    assert good["token"] not in caplog.text
    assert unknown not in caplog.text
    assert hash_invitation_token(good["token"]) not in caplog.text
    assert hash_invitation_token(unknown) not in caplog.text
