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
    AttemptEvent,
    AttemptEventType,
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
from app.services import (
    candidate_reentry,
    invitation_validation,
    recording_interruption,
    recording_session,
)
from app.api.v1 import candidate_recordings
from app.services.recording_interruption import (
    InterruptionSource,
    report_source_recovered,
    report_source_unavailable,
)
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
def server_clock(monkeypatch):
    clock = {"now": NOW}
    monkeypatch.setattr(recording_interruption, "_utc_now", lambda: clock["now"])
    return clock


@pytest.fixture
def client(db, monkeypatch, server_clock):
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db
    monkeypatch.setattr(invitation_validation, "_utc_now", lambda: NOW)
    monkeypatch.setattr(recording_session, "_utc_now", lambda: NOW)
    # Issue #144: the session ownership guard reads the server clock to decide
    # whether the attempt's deadline has passed, so it must share the test clock.
    monkeypatch.setattr(candidate_reentry, "_utc_now", lambda: NOW)
    # Issue #144: a claim requires a usable derivation secret. Without one the
    # route refuses before writing, so every ownership test would see a 500.
    monkeypatch.setattr(
        candidate_recordings,
        "load_session_capability_derivation_secret",
        lambda: _Secret(_DERIVATION_SECRET),
    )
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


@pytest.fixture(autouse=True)
def _fresh_browser():
    """Reset the simulated browser's capability before every test.

    Issue #144 makes the first recording-session call hand ownership to the
    browser, and every later call present that capability back. ``post`` plays
    the browser: it sends whatever capability it was last given and keeps any new
    one. Resetting per test keeps one test's capability out of the next.
    """

    _BROWSER["capability"] = None
    _BROWSER["nonce"] = "a1" * 32
    yield
    _BROWSER["capability"] = None
    _BROWSER["nonce"] = "a1" * 32


# The capability the simulated browser currently holds for this test.
_BROWSER = {"capability": None}

# The browser's stable bootstrap nonce. Issue #144 derives the capability from it,
# so a real browser keeps it for the life of the attempt and resends it verbatim on
# every retry; that is what makes a lost response recoverable.
_BROWSER["nonce"] = "a1" * 32

# The dedicated Backend derivation secret. Not an invitation token, not a database
# credential, not the Agent Service shared secret.
_DERIVATION_SECRET = "k" * 48


class _Secret:
    """The slice of ``SecretStr`` the route reads."""

    def __init__(self, value):
        self._value = value

    def get_secret_value(self):
        return self._value


_UNSET = object()


def post(
    client,
    token,
    *,
    source="webcam",
    session_id=None,
    as_other_browser=False,
    capability=_UNSET,
    **extra,
):
    """Post as the owning browser, presenting and keeping the capability.

    ``as_other_browser`` sends no capability at all, which is how a second
    browser is simulated: it must be refused once the attempt has an owner.
    ``capability`` sends an explicit value instead of the held one.
    """

    payload = {
        "token": token,
        "session_id": str(session_id or uuid4()),
        "source": source,
        **extra,
    }
    if capability is not _UNSET:
        payload["session_capability"] = capability
    elif not as_other_browser:
        payload["session_capability"] = _BROWSER["capability"]
    # A second browser is a different browser: it has its own nonce, which is why
    # it cannot reproduce the owner's capability.
    payload["bootstrap_nonce"] = (
        "b2" * 32 if as_other_browser else _BROWSER["nonce"]
    )

    response = client.post(ENDPOINT, json=payload)
    if (
        response.status_code == 200
        and not as_other_browser
        and capability is _UNSET
    ):
        handed_over = response.json().get("session_capability")
        if handed_over is not None:
            _BROWSER["capability"] = handed_over
    return response


def initialize_recording_sources(client, token, session_id):
    """Create and start each persisted source through the public API."""

    for source in ("webcam", "screen"):
        assert post(
            client, token, source=source, session_id=session_id
        ).status_code == 200
        assert post(
            client, token, source=source, session_id=session_id, status="Starting"
        ).status_code == 200
        response = post(
            client,
            token,
            source=source,
            session_id=session_id,
            status="Recording",
            media_type="video/webm",
        )
        assert response.status_code == 200
    return response


def attempt_events(db):
    return list(
        db.scalars(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == 1)
            .order_by(AttemptEvent.occurred_at, AttemptEvent.id)
        ).all()
    )


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def iso_z(value):
    return as_utc(value).isoformat().replace("+00:00", "Z")


def rows(db):
    db.expire_all()
    return list(db.scalars(select(RecordingMetadata)).all())


def current_attempt(db):
    db.expire_all()
    return db.get(AssessmentAttempt, 1)


@pytest.mark.parametrize("source", ["webcam", "screen"])
def test_recording_source_interruption_and_recovery_are_server_authoritative(
    client, db, server_clock, source
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)
    original_deadline = as_utc(current_attempt(db).deadline_at)

    interrupted = post(
        client,
        seeded["token"],
        source=source,
        session_id=session_id,
        status="Interrupted",
    )
    assert interrupted.status_code == 200
    body = interrupted.json()
    assert body["recovery"] == {
        "paused": True,
        "open_sources": [source],
        "deadline_at": iso_z(NOW + timedelta(seconds=120)),
        "remaining_seconds": 120,
    }
    assert body["webcam_ready"] is (source != "webcam")
    assert body["screen_ready"] is (source != "screen")
    assert current_attempt(db).status is AttemptStatus.IN_PROGRESS
    assert as_utc(current_attempt(db).deadline_at) == original_deadline
    recording = {row.source: row for row in rows(db)}[source]
    assert recording.status is RecordingStatus.INTERRUPTED
    start_type = (
        AttemptEventType.CAMERA_STOPPED
        if source == "webcam"
        else AttemptEventType.SCREEN_SHARE_STOPPED
    )
    starts = [event for event in attempt_events(db) if event.event_type is start_type]
    assert len(starts) == 1
    assert as_utc(starts[0].occurred_at) == NOW

    server_clock["now"] = NOW + timedelta(seconds=60)
    recovered = post(
        client,
        seeded["token"],
        source=source,
        session_id=session_id,
        status="Recording",
    )
    assert recovered.status_code == 200
    recovery = recovered.json()["recovery"]
    assert recovery["paused"] is False
    assert recovery["open_sources"] == []
    assert recovery["deadline_at"] is None
    assert recovery["remaining_seconds"] == 60
    assert current_attempt(db).status is AttemptStatus.IN_PROGRESS
    assert as_utc(current_attempt(db).deadline_at) == original_deadline + timedelta(
        seconds=60
    )
    recording = {row.source: row for row in rows(db)}[source]
    assert recording.status is RecordingStatus.RECORDING
    gaps = [
        event
        for event in attempt_events(db)
        if event.event_type is AttemptEventType.RECORDING_GAP
    ]
    assert len(gaps) == 1
    assert gaps[0].duration_seconds == 60
    assert as_utc(gaps[0].occurred_at) == NOW + timedelta(seconds=60)
    assert gaps[0].event_metadata == {"source": source}

    # A repeated recovery report is idempotent and cannot pay the same gap twice.
    repeated = post(
        client,
        seeded["token"],
        source=source,
        session_id=session_id,
        status="Recording",
    )
    assert repeated.status_code == 200
    assert len(
        [
            event
            for event in attempt_events(db)
            if event.event_type is AttemptEventType.RECORDING_GAP
        ]
    ) == 1
    assert as_utc(current_attempt(db).deadline_at) == original_deadline + timedelta(
        seconds=60
    )


def test_overlapping_recording_sources_pause_once_and_extend_once(
    client, db, server_clock
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)
    base_deadline = as_utc(current_attempt(db).deadline_at)

    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Interrupted",
    ).status_code == 200
    server_clock["now"] = NOW + timedelta(seconds=30)
    both = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Interrupted",
    )
    assert both.status_code == 200
    assert both.json()["recovery"]["open_sources"] == ["screen", "webcam"]
    assert datetime.fromisoformat(
        both.json()["recovery"]["deadline_at"]
    ) == NOW + timedelta(seconds=120)

    server_clock["now"] = NOW + timedelta(seconds=60)
    one_recovered = post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    )
    assert one_recovered.status_code == 200
    assert one_recovered.json()["recovery"]["paused"] is True
    assert one_recovered.json()["recovery"]["open_sources"] == ["screen"]
    assert as_utc(current_attempt(db).deadline_at) == base_deadline

    server_clock["now"] = NOW + timedelta(seconds=90)
    all_recovered = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Recording",
    )
    assert all_recovered.status_code == 200
    assert all_recovered.json()["recovery"]["paused"] is False
    assert as_utc(current_attempt(db).deadline_at) == base_deadline + timedelta(
        seconds=90
    )
    assert current_attempt(db).status is AttemptStatus.IN_PROGRESS


def test_touching_recording_intervals_share_the_cumulative_120_second_budget(
    client, db, server_clock
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)
    base_deadline = as_utc(current_attempt(db).deadline_at)

    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Interrupted",
    ).status_code == 200
    server_clock["now"] = NOW + timedelta(seconds=60)
    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    ).status_code == 200
    # The screen outage starts at the same server instant the webcam recovers.
    screen_down = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Interrupted",
    )
    assert screen_down.status_code == 200
    assert datetime.fromisoformat(
        screen_down.json()["recovery"]["deadline_at"]
    ) == NOW + timedelta(seconds=120)
    assert screen_down.json()["recovery"]["remaining_seconds"] == 60

    server_clock["now"] = NOW + timedelta(seconds=120)
    exactly_at_budget = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Recording",
    )
    assert exactly_at_budget.status_code == 200
    assert exactly_at_budget.json()["recovery"]["remaining_seconds"] == 0
    assert current_attempt(db).status is AttemptStatus.IN_PROGRESS
    assert as_utc(current_attempt(db).deadline_at) == base_deadline + timedelta(
        seconds=120
    )
    assert sum(
        event.duration_seconds or 0
        for event in attempt_events(db)
        if event.event_type is AttemptEventType.RECORDING_GAP
    ) == 120


def test_recovery_response_preserves_fractional_server_deadline(
    client, db, server_clock
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)

    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Interrupted",
    ).status_code == 200
    server_clock["now"] = NOW + timedelta(seconds=1.234)
    recovered = post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    )
    assert recovered.status_code == 200

    server_clock["now"] = NOW + timedelta(seconds=2)
    interrupted_again = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Interrupted",
    )
    assert interrupted_again.status_code == 200
    recovery_deadline = datetime.fromisoformat(
        interrupted_again.json()["recovery"]["deadline_at"]
    )
    assert recovery_deadline == NOW + timedelta(seconds=120.766)


def test_recovery_after_cumulative_budget_is_rejected_and_interrupts_attempt(
    client, db, server_clock
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)
    base_deadline = as_utc(current_attempt(db).deadline_at)

    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Interrupted",
    ).status_code == 200
    server_clock["now"] = NOW + timedelta(seconds=70)
    assert post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    ).status_code == 200
    server_clock["now"] = NOW + timedelta(seconds=80)
    assert post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Interrupted",
    ).status_code == 200
    screen_down = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Interrupted",
    )
    assert screen_down.status_code == 200
    assert datetime.fromisoformat(
        screen_down.json()["recovery"]["deadline_at"]
    ) == NOW + timedelta(seconds=130)
    assert screen_down.json()["recovery"]["remaining_seconds"] == 50

    server_clock["now"] = NOW + timedelta(seconds=131)
    refused = post(
        client, seeded["token"], source="screen", session_id=session_id,
        status="Recording",
    )
    assert refused.status_code == 409
    assert current_attempt(db).status is AttemptStatus.INTERRUPTED
    assert as_utc(current_attempt(db).deadline_at) == base_deadline + timedelta(
        seconds=70
    )
    events = attempt_events(db)
    assert not any(
        event.event_type is AttemptEventType.RECORDING_GAP
        and event.event_metadata.get("source") == "screen"
        for event in events
    )
    assert {row.source: row.status for row in rows(db)}["screen"] is RecordingStatus.INTERRUPTED


def test_internet_outage_is_separate_from_api_recording_recovery_state(
    client, db, server_clock
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], session_id)
    base_deadline = as_utc(current_attempt(db).deadline_at)

    report_source_unavailable(db, 1, InterruptionSource.INTERNET)
    network_only = post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    )
    assert network_only.status_code == 200
    assert network_only.json()["recovery"] == {
        "paused": False,
        "open_sources": [],
        "deadline_at": None,
        "remaining_seconds": 120,
    }
    assert as_utc(current_attempt(db).deadline_at) == base_deadline

    server_clock["now"] = NOW + timedelta(seconds=30)
    recording_down = post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Interrupted",
    )
    assert recording_down.status_code == 200
    assert datetime.fromisoformat(
        recording_down.json()["recovery"]["deadline_at"]
    ) == NOW + timedelta(seconds=150)

    server_clock["now"] = NOW + timedelta(seconds=90)
    recording_up = post(
        client, seeded["token"], source="webcam", session_id=session_id,
        status="Recording",
    )
    assert recording_up.status_code == 200
    assert recording_up.json()["recovery"]["paused"] is False
    assert as_utc(current_attempt(db).deadline_at) == base_deadline + timedelta(
        seconds=60
    )
    report_source_recovered(db, 1, InterruptionSource.INTERNET)
    assert as_utc(current_attempt(db).deadline_at) == base_deadline + timedelta(
        seconds=60
    )


def test_client_timestamps_attempt_status_and_deadline_are_rejected(client, db):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    session_id = uuid4()
    common = {"token": seeded["token"], "session_id": str(session_id), "source": "webcam"}
    for field, value in (
        ("occurred_at", NOW.isoformat()),
        ("client_timestamp", NOW.isoformat()),
        ("attempt_status", "Interrupted"),
        ("deadline_at", (NOW + timedelta(days=1)).isoformat()),
    ):
        response = client.post(ENDPOINT, json={**common, "status": "Interrupted", field: value})
        assert response.status_code == 422
        assert seeded["token"] not in response.text
    assert rows(db) == []
    assert attempt_events(db) == []


def test_logical_session_id_does_not_select_attempt_and_invalid_values_are_rejected(
    client, db
):
    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    initialized_session_id = uuid4()
    initialize_recording_sources(client, seeded["token"], initialized_session_id)

    correlation_id = uuid4()
    interrupted = post(
        client,
        seeded["token"],
        source="webcam",
        session_id=correlation_id,
        status="Interrupted",
    )
    assert interrupted.status_code == 200
    assert interrupted.json()["session_id"] == str(correlation_id)
    assert {row.source: row.status for row in rows(db)}["webcam"] is RecordingStatus.INTERRUPTED

    malformed_session = client.post(
        ENDPOINT,
        json={
            "token": seeded["token"],
            "session_id": "not-a-uuid",
            "source": "webcam",
            "status": "Recording",
        },
    )
    unsupported_source = client.post(
        ENDPOINT,
        json={
            "token": seeded["token"],
            "session_id": str(correlation_id),
            "source": "internet",
            "status": "Interrupted",
        },
    )
    assert malformed_session.status_code == 422
    assert unsupported_source.status_code == 422
    assert seeded["token"] not in malformed_session.text
    assert seeded["token"] not in unsupported_source.text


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


# ---------------------------------------------------------------------------
# Issue #144: the initial session handoff and single-browser ownership
# ---------------------------------------------------------------------------


def test_the_first_call_hands_over_a_capability_and_persists_only_its_digest(client, db):
    seeded = seed(db)

    response = post(client, seeded["token"])

    assert response.status_code == 200
    capability = response.json()["session_capability"]
    assert capability is not None
    assert _BROWSER["capability"] == capability

    attempt = current_attempt(db)
    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash != capability
    assert len(attempt.active_session_id_hash) == 64
    # The raw capability is never stored, and the digest is never returned.
    assert capability not in attempt.active_session_id_hash
    assert attempt.active_session_id_hash not in response.text


def test_the_capability_is_handed_over_exactly_once(client, db):
    seeded = seed(db)
    first = post(client, seeded["token"])
    second = post(client, seeded["token"], source="screen")

    assert first.json()["session_capability"] is not None
    assert second.status_code == 200
    assert second.json()["session_capability"] is None


def test_both_sources_share_the_one_capability(client, db):
    seeded = seed(db)
    session_id = uuid4()

    initialize_recording_sources(client, seeded["token"], session_id)

    attempt = current_attempt(db)
    assert attempt.active_session_id_hash is not None
    rows_by_source = {row.source: row for row in rows(db)}
    assert set(rows_by_source) == {"webcam", "screen"}


def test_a_second_browser_cannot_take_over_the_session(client, db):
    seeded = seed(db)
    first = post(client, seeded["token"])
    original_digest = current_attempt(db).active_session_id_hash

    intruder = post(client, seeded["token"], as_other_browser=True)

    assert first.status_code == 200
    assert intruder.status_code == 409
    assert current_attempt(db).active_session_id_hash == original_digest


def test_a_second_browser_cannot_take_over_with_its_own_capability(client, db):
    seeded = seed(db)
    post(client, seeded["token"])
    original_digest = current_attempt(db).active_session_id_hash

    response = post(
        client,
        seeded["token"],
        capability="A" * 43,
    )

    assert response.status_code == 409
    assert current_attempt(db).active_session_id_hash == original_digest


def test_a_blocked_takeover_is_recorded_as_a_concurrent_session_event(client, db):
    seeded = seed(db)
    post(client, seeded["token"])

    post(client, seeded["token"], as_other_browser=True)

    types = [event.event_type for event in attempt_events(db)]
    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED in types


def test_the_owning_browser_may_repeat_its_request_idempotently(client, db):
    seeded = seed(db)
    session_id = uuid4()
    first = post(client, seeded["token"], session_id=session_id)
    digest_after_first = current_attempt(db).active_session_id_hash

    again = post(client, seeded["token"], session_id=session_id, source="webcam")

    assert first.status_code == 200
    assert again.status_code == 200
    assert current_attempt(db).active_session_id_hash == digest_after_first


def test_the_response_never_exposes_the_persisted_digest(client, db):
    seeded = seed(db)

    response = post(client, seeded["token"])

    digest = current_attempt(db).active_session_id_hash
    assert digest not in response.text
    assert "active_session_id_hash" not in response.text


def test_the_capability_is_not_logged(client, db, caplog):
    seeded = seed(db)
    caplog.set_level(logging.DEBUG)

    response = post(client, seeded["token"])

    capability = response.json()["session_capability"]
    assert capability not in caplog.text
