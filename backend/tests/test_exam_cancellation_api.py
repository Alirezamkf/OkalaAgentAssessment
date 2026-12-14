"""API tests for the Issue #155 HR exam cancellation endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router registered in ``app.main``, with only the database session replaced by an
in-memory SQLite session. Every request therefore runs the real authentication
dependency, the real ``ExamResponse`` schema, and the real Issue #154
``cancel_exam`` service; nothing about the cancellable-state rule, the attempt
walk, the terminal-attempt preservation, or the recording finalization is
simulated.

The SQLite schema mirrors the constraints the migrations put on ``users``,
``user_sessions``, ``exams``, ``exam_invitations``, ``assessment_attempts``, and
``recording_metadata``. Foreign keys are enforced so a missing creator or a
mismatched invitation fails the same way it fails in production.

Why the DDL is written by hand
------------------------------
``Base.metadata.create_all()`` must not be used here, for the reason recorded in
``test_exam_publication_validation.py``: the production schema enforces "at most
one correct option per question" with a **partial** unique index, and SQLite
compiles that index without its ``WHERE`` clause, turning it into a full unique
index on ``exam_question_id`` that would reject every question's second option.
The DDL below therefore omits that index, and it also omits the tables this
route cannot reach.

Assertions are made on observable HTTP responses and on persisted rows. Where a
behaviour is not observable that way, the test says so and asserts the
documented contract directly instead.

What this suite deliberately does not claim
-------------------------------------------
SQLite does not enforce PostgreSQL row-level locking, so nothing here proves
``FOR UPDATE`` contention, lock ordering under concurrency, or serialization
between two simultaneous cancellations. Those are properties of the Issue #154
service and its own suite; this file tests the HTTP surface.
"""

import ast
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder when the environment has
# not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import exams as exams_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.candidate import Candidate  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.services.exam_cancellation import (  # noqa: E402
    ExamCancellationRecordingFinalizationError,
)
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams"

AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

#: The exact field set ``ExamResponse`` exposes. The route must return nothing
#: else, so this is pinned rather than sampled.
EXAM_RESPONSE_FIELDS = {
    "id",
    "name",
    "exam_template_id",
    "duration_minutes",
    "available_from",
    "available_until",
    "status",
}

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, "
    "role VARCHAR(32) CHECK (role IS NULL OR role IN "
    "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL, "
    "email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(trim(name)) >= 1), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER NOT NULL, "
    "exam_id INTEGER NOT NULL, token_hash VARCHAR(64) NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Pending', created_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, failed_identity_attempts INTEGER NOT NULL DEFAULT 0, "
    "identity_locked_until DATETIME, identity_verified_at DATETIME, "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "UNIQUE(token_hash), UNIQUE(id, candidate_id, exam_id), UNIQUE(id, exam_id), "
    "CHECK(failed_identity_attempts >= 0))",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Not Started', "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, started_at DATETIME, "
    "completed_at DATETIME, deadline_at DATETIME, "
    "current_question_position INTEGER, official_score NUMERIC(10,2), "
    "max_score NUMERIC(10,2), hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', "
    "hr_decided_by_id INTEGER, hr_decision_updated_at DATETIME, "
    "active_session_id_hash VARCHAR(64), previous_session_id_hash VARCHAR(64), session_generation INTEGER NOT NULL DEFAULT 0, "
    "FOREIGN KEY(exam_invitation_id, candidate_id, exam_id) "
    "REFERENCES exam_invitations(id, candidate_id, exam_id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(hr_decided_by_id) REFERENCES users(id), "
    "UNIQUE(exam_invitation_id), UNIQUE(id, exam_invitation_id), "
    "CHECK(current_question_position IS NULL OR current_question_position >= 1), "
    "CHECK((hr_decision = 'Unset' AND hr_decided_by_id IS NULL "
    "AND hr_decision_updated_at IS NULL) OR (hr_decision <> 'Unset' "
    "AND hr_decided_by_id IS NOT NULL AND hr_decision_updated_at IS NOT NULL)))",
    "CREATE TABLE recording_metadata ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id INTEGER NOT NULL, "
    "source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, "
    "started_at DATETIME, ended_at DATETIME, file_size_bytes BIGINT, "
    "media_type VARCHAR(100), storage_reference VARCHAR(1024), "
    "FOREIGN KEY(attempt_id) REFERENCES assessment_attempts(id), "
    "UNIQUE(attempt_id, source), "
    "CHECK(file_size_bytes IS NULL OR file_size_bytes >= 0), "
    "CHECK(ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at), "
    "CHECK(source IN ('webcam', 'screen')), "
    "CHECK(status IN ('Pending', 'Starting', 'Recording', 'Interrupted', "
    "'Failed', 'Completed')))",
]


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

    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)

    # ``expire_on_commit=False`` mirrors ``SessionLocal`` in
    # ``app.database.connection``. With the SQLAlchemy default the route's commit
    # expires the instance and the response is re-read from SQLite, which has no
    # timezone-aware storage type and would hand back naive datetimes.
    # ``autoflush=False`` also mirrors production, so a read does not flush
    # pending state behind the service's back.
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def make_hr(db: Session, username: str, role: HRRole) -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.commit()
    return user


def make_technical(db: Session, username: str = "tech.user") -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Technical User",
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name="Technical User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: User) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def hr_actor(db: Session, role: HRRole = HRRole.HR) -> tuple[User, dict[str, str]]:
    user = make_hr(db, "actor", role)
    return user, auth_header(db, user)


def make_exam(
    db: Session,
    *,
    name: str = "20261201",
    created_by_hr_user_id: int = 1,
    status: ExamStatus = ExamStatus.CREATED,
) -> Exam:
    exam = Exam(
        name=name,
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=created_by_hr_user_id,
        status=status,
    )
    db.add(exam)
    db.commit()
    return exam


def make_attempt(
    db: Session,
    exam: Exam,
    *,
    status: AttemptStatus = AttemptStatus.NOT_STARTED,
    completed_at: datetime | None = None,
    official_score=None,
    hr_decision: str = "Unset",
    hr_decided_by_id: int | None = None,
) -> AssessmentAttempt:
    """Create one candidate, invitation, and attempt for ``exam``."""

    candidate = Candidate(first_name="Mina", last_name="Karimi")
    db.add(candidate)
    db.flush()

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=f"hash-{exam.id}-{candidate.id}",
        created_at=AVAILABLE_FROM,
        expires_at=AVAILABLE_UNTIL,
    )
    db.add(invitation)
    db.flush()

    decided_at = AVAILABLE_FROM if hr_decision != "Unset" else None

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        completed_at=completed_at,
        official_score=official_score,
        hr_decision=hr_decision,
        hr_decided_by_id=hr_decided_by_id,
        hr_decision_updated_at=decided_at,
    )
    db.add(attempt)
    db.commit()
    return attempt


def make_recording(
    db: Session,
    attempt: AssessmentAttempt,
    *,
    source: str = "webcam",
    status: RecordingStatus = RecordingStatus.RECORDING,
    started_at: datetime | None = AVAILABLE_FROM,
) -> RecordingMetadata:
    recording = RecordingMetadata(
        attempt_id=attempt.id,
        source=source,
        status=status,
        started_at=started_at,
    )
    db.add(recording)
    db.commit()
    return recording


def as_utc(value: datetime) -> datetime:
    """Attach UTC to a value SQLite handed back without a timezone.

    SQLite has no timezone-aware storage type, so a ``DateTime(timezone=True)``
    column round-trips as a naive datetime. The instant is unchanged; only the
    offset is lost, so the tests compare instants rather than tzinfo objects.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def stored_exam(db: Session, exam_id: int = 1) -> Exam:
    """A fresh read of persisted state, not the identity map of the request."""

    db.expire_all()
    return db.scalars(select(Exam).where(Exam.id == exam_id)).one()


def stored_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    db.expire_all()
    return db.scalars(
        select(AssessmentAttempt).where(AssessmentAttempt.id == attempt_id)
    ).one()


def stored_recordings(db: Session, attempt_id: int) -> list[RecordingMetadata]:
    db.expire_all()
    return list(
        db.scalars(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt_id)
        ).all()
    )


def seed_actor_and_exam(
    db: Session,
    *,
    role: HRRole = HRRole.HR,
    status: ExamStatus = ExamStatus.CREATED,
) -> tuple[dict[str, str], Exam]:
    actor, headers = hr_actor(db, role)
    exam = make_exam(db, created_by_hr_user_id=actor.id, status=status)
    return headers, exam


def cancel_url(exam_id: int) -> str:
    return f"{URL}/{exam_id}/cancellation"


# ---------------------------------------------------------------------------
# Successful cancellation
# ---------------------------------------------------------------------------


def test_cancelling_a_created_exam_returns_200_and_cancelled_status(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.CREATED)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "Cancelled"
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_cancelling_a_published_exam_returns_200_and_cancelled_status(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert response.json()["status"] == "Cancelled"
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_cancellation_is_allowed_after_an_attempt_has_started(client, db) -> None:
    """PRD: cancellation stays available for a Published exam with live attempts."""

    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED
    assert stored_attempt(db, attempt.id).status is AttemptStatus.CANCELLED


def test_cancellation_returns_the_existing_exam_response_fields_only(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert set(response.json()) == EXAM_RESPONSE_FIELDS


def test_cancellation_response_leaks_no_candidate_attempt_or_recording_data(
    client, db
) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam")
    make_recording(db, attempt, source="screen")

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    body = response.text.lower()
    for forbidden in (
        "attempt",
        "candidate",
        "recording",
        "webcam",
        "screen",
        "token",
        "answer",
        "score",
        "storage",
    ):
        assert forbidden not in body


# ---------------------------------------------------------------------------
# Authorization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_permitted_hr_role_can_cancel_an_exam(client, db, role) -> None:
    headers, exam = seed_actor_and_exam(db, role=role)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_an_unauthenticated_request_is_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.post(cancel_url(exam.id))

    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_a_malformed_bearer_token_is_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.post(
        cancel_url(exam.id), headers={"Authorization": "Bearer not-a-real-token"}
    )

    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_technical_support_cannot_cancel_an_exam(client, db) -> None:
    technical = make_technical(db)
    headers = auth_header(db, technical)
    exam = make_exam(db, created_by_hr_user_id=technical.id)

    response = client.post(cancel_url(exam.id), headers=headers)

    # The Technical Support identity never resolves to an AuthenticatedHR, so the
    # shared dependency rejects it before the handler runs.
    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Not found
# ---------------------------------------------------------------------------


def test_a_missing_exam_returns_404_with_a_fixed_message(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.post(cancel_url(999_999), headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}


def test_the_404_message_does_not_echo_the_requested_id(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.post(cancel_url(424_242), headers=headers)

    assert response.status_code == 404
    assert "424242" not in response.text
    assert "424_242" not in response.text


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_repeated_cancellation_returns_200_with_cancelled_status(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)

    first = client.post(cancel_url(exam.id), headers=headers)
    second = client.post(cancel_url(exam.id), headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["status"] == "Cancelled"
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_repeated_cancellation_does_not_rewrite_attempt_completion_times(
    client, db
) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    client.post(cancel_url(exam.id), headers=headers)
    first_completed_at = stored_attempt(db, attempt.id).completed_at

    client.post(cancel_url(exam.id), headers=headers)

    assert first_completed_at is not None
    assert as_utc(stored_attempt(db, attempt.id).completed_at) == as_utc(
        first_completed_at
    )


# ---------------------------------------------------------------------------
# Attempt-state preservation
# ---------------------------------------------------------------------------


def test_open_attempts_are_cancelled_and_stamped(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    not_started = make_attempt(db, exam, status=AttemptStatus.NOT_STARTED)
    in_progress = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    for attempt_id in (not_started.id, in_progress.id):
        stored = stored_attempt(db, attempt_id)
        assert stored.status is AttemptStatus.CANCELLED
        assert stored.completed_at is not None


@pytest.mark.parametrize(
    "terminal_status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempts_are_preserved(client, db, terminal_status) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    original_completed_at = AVAILABLE_FROM + timedelta(minutes=5)
    terminal = make_attempt(
        db,
        exam,
        status=terminal_status,
        completed_at=original_completed_at,
        official_score=7,
    )

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    stored = stored_attempt(db, terminal.id)
    assert stored.status is terminal_status
    # The terminal attempt keeps its own completion instant; cancellation does
    # not restamp a row it did not transition.
    assert as_utc(stored.completed_at) == original_completed_at
    assert stored.official_score == 7


def test_a_mixed_exam_cancels_only_the_open_attempts(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    open_attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    submitted = make_attempt(db, exam, status=AttemptStatus.SUBMITTED)
    timed_out = make_attempt(db, exam, status=AttemptStatus.TIMED_OUT)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert stored_attempt(db, open_attempt.id).status is AttemptStatus.CANCELLED
    assert stored_attempt(db, submitted.id).status is AttemptStatus.SUBMITTED
    assert stored_attempt(db, timed_out.id).status is AttemptStatus.TIMED_OUT


def test_cancellation_preserves_hr_decision_and_score(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    actor_id = stored_exam(db, exam.id).created_by_hr_user_id
    attempt = make_attempt(
        db,
        exam,
        status=AttemptStatus.SUBMITTED,
        official_score=9,
        hr_decision="Accepted",
        hr_decided_by_id=actor_id,
    )

    client.post(cancel_url(exam.id), headers=headers)

    stored = stored_attempt(db, attempt.id)
    assert stored.hr_decision.value == "Accepted"
    assert stored.hr_decided_by_id == actor_id
    assert stored.official_score == 9


# ---------------------------------------------------------------------------
# Recording finalization
# ---------------------------------------------------------------------------


def test_active_recordings_are_completed_for_a_cancelled_attempt(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam", status=RecordingStatus.RECORDING)
    make_recording(db, attempt, source="screen", status=RecordingStatus.RECORDING)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 200
    recordings = stored_recordings(db, attempt.id)
    assert {r.status for r in recordings} == {RecordingStatus.COMPLETED}
    assert all(r.ended_at is not None for r in recordings)


def test_recordings_are_not_deleted_or_retention_changed(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam", status=RecordingStatus.RECORDING)

    client.post(cancel_url(exam.id), headers=headers)

    recordings = stored_recordings(db, attempt.id)
    assert len(recordings) == 1
    assert recordings[0].storage_reference is None


def test_a_recording_finalization_failure_returns_500_and_rolls_back(
    client, db, monkeypatch
) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    def boom(*_args, **_kwargs):
        raise ExamCancellationRecordingFinalizationError(
            "Attempt 1 ended while webcam recording was Pending", attempt_id=attempt.id
        )

    monkeypatch.setattr(exams_module, "cancel_exam", boom)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be cancelled"}
    # The failure message names the attempt and the source; neither may leak.
    assert "Pending" not in response.text
    assert "webcam" not in response.text
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED
    assert stored_attempt(db, attempt.id).status is AttemptStatus.IN_PROGRESS


def test_a_pending_recording_aborts_the_whole_cancellation(client, db) -> None:
    """The real service raises here; nothing may be committed."""

    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam", status=RecordingStatus.PENDING)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be cancelled"}
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED
    assert stored_attempt(db, attempt.id).status is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# Database failure
# ---------------------------------------------------------------------------


def test_a_database_failure_returns_500_and_rolls_back(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)

    def boom(*_args, **_kwargs):
        raise SQLAlchemyError("connection lost")

    monkeypatch.setattr(exams_module, "cancel_exam", boom)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be cancelled"}
    assert "connection lost" not in response.text
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_a_failed_commit_returns_500_and_leaves_the_exam_unchanged(
    client, db, monkeypatch
) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = client.post(cancel_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json() == {"detail": "Exam could not be cancelled"}
    monkeypatch.undo()
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_an_unexpected_exception_is_reraised_not_translated(
    client, db, monkeypatch
) -> None:
    headers, exam = seed_actor_and_exam(db)

    def boom(*_args, **_kwargs):
        raise RuntimeError("unexpected defect")

    monkeypatch.setattr(exams_module, "cancel_exam", boom)

    with pytest.raises(RuntimeError, match="unexpected defect"):
        client.post(cancel_url(exam.id), headers=headers)

    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# No request body
# ---------------------------------------------------------------------------


def test_a_request_body_cannot_supply_attempt_ids_or_states(client, db) -> None:
    """A body is ignored: the path id and the service decide everything."""

    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    response = client.post(
        cancel_url(exam.id),
        json={
            "exam_id": 999,
            "status": "Published",
            "attempt_ids": [],
            "attempt_statuses": {str(attempt.id): "Submitted"},
        },
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()["id"] == exam.id
    assert response.json()["status"] == "Cancelled"
    # The supplied attempt state was not applied; the service cancelled it.
    assert stored_attempt(db, attempt.id).status is AttemptStatus.CANCELLED


def test_a_body_cannot_target_a_different_exam(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)
    other = make_exam(db, name="20261202", created_by_hr_user_id=1)

    response = client.post(
        cancel_url(exam.id), json={"exam_id": other.id}, headers=headers
    )

    assert response.status_code == 200
    assert response.json()["id"] == exam.id
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED
    assert stored_exam(db, other.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def test_cancellation_route_is_registered_on_the_production_app() -> None:
    paths = {route.path for route in app.routes}
    assert "/api/v1/exams/{exam_id}/cancellation" in paths


def test_cancellation_route_uses_post() -> None:
    for route in app.routes:
        if getattr(route, "path", None) == "/api/v1/exams/{exam_id}/cancellation":
            assert "POST" in route.methods
            return
    raise AssertionError("cancellation route not found")


def test_a_get_request_to_the_cancellation_route_is_not_allowed(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.get(cancel_url(exam.id), headers=headers)

    assert response.status_code == 405
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Route owns no business rule
# ---------------------------------------------------------------------------


def test_the_route_delegates_to_the_issue_154_service() -> None:
    """The handler must call ``cancel_exam`` and own no cancellation logic."""

    source = Path(exams_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    handler = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "cancel_exam_route"
    )
    called = {
        node.func.id
        for node in ast.walk(handler)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "cancel_exam" in called

    # The handler must not reach for the models the service already owns, and it
    # must not write a status itself. Only executable code is inspected: the
    # docstring legitimately names these types to explain that the handler never
    # touches them, so a plain source scan would fail on its own prose.
    code_nodes = [
        node
        for node in ast.walk(handler)
        if not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
    ]
    code = "\n".join(
        ast.get_source_segment(source, node) or ""
        for node in code_nodes
        if isinstance(node, (ast.Call, ast.Attribute, ast.Name))
    )
    for forbidden in (
        "AssessmentAttempt",
        "RecordingMetadata",
        "ExamStatus.CANCELLED",
        "AttemptStatus",
    ):
        assert forbidden not in code
