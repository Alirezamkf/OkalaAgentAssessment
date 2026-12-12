"""API tests for the Issue #84 candidate registration endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router registered in ``app.main``, with only the database session replaced by an
in-memory SQLite session. Every request therefore runs the real authentication
dependency, the real ``CandidateInvitationRequest``/``CandidateInvitationResponse``
schemas, and the real Issue #80 ``register_candidate_for_exam`` service; nothing
about candidate reuse, phone canonicalization, question-selection validation, or
token generation is simulated.

The SQLite schema mirrors the constraints the migrations put on the tables this
route touches. Foreign keys are enforced so a missing creator or exam fails the
same way it fails in production.

Why the DDL is written by hand
------------------------------
``Base.metadata.create_all()`` must not be used here, for the reason recorded in
``test_exam_publication_validation.py``: the production schema enforces "at most
one correct option per question" with a **partial** unique index, and SQLite
compiles that index without its ``WHERE`` clause, turning it into a full unique
index on ``exam_question_id`` that would reject every question's second option.
The DDL below therefore omits that index.

Token secrecy
-------------
The raw invitation token is a credential. These tests assert it is returned once,
that only its digest is persisted, and that it never appears in logs or in an
error response body.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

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
from app.core.security import token_digest  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.candidate import Candidate  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import ExamTemplateQuestionOption  # noqa: E402
from app.models.hr_user import HRUser  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402
from app.services.invitation_token import InvitationTokenUnavailableError  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams"

AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, "
    "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50), "
    "CHECK(length(trim(first_name)) >= 1), CHECK(length(trim(last_name)) >= 1))",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id))",
    "CREATE TABLE exam_template_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_template_id INTEGER NOT NULL, "
    "question_text TEXT NOT NULL, position INTEGER NOT NULL, score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id) ON DELETE CASCADE, "
    "UNIQUE(exam_template_id, position))",
    "CREATE TABLE exam_template_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_template_question_id INTEGER NOT NULL, "
    "option_text TEXT NOT NULL, position INTEGER NOT NULL, is_correct BOOLEAN NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_question_id) REFERENCES exam_template_questions(id) ON DELETE CASCADE, "
    "UNIQUE(exam_template_question_id, position))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(trim(name)) >= 1), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE exam_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, score INTEGER NOT NULL, image_reference VARCHAR(500), "
    "FOREIGN KEY(exam_invitation_id) REFERENCES exam_invitations(id) ON DELETE CASCADE, "
    "UNIQUE(exam_invitation_id, id))",
    "CREATE TABLE exam_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_question_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, is_correct BOOLEAN NOT NULL, position INTEGER NOT NULL, "
    "FOREIGN KEY(exam_invitation_id, exam_question_id) "
    "REFERENCES exam_questions(exam_invitation_id, id) ON DELETE CASCADE, "
    "UNIQUE(exam_question_id, position))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER NOT NULL, "
    "exam_id INTEGER NOT NULL, token_hash VARCHAR(64) NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Pending', created_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, failed_identity_attempts INTEGER NOT NULL DEFAULT 0, "
    "identity_locked_until DATETIME, "
    # Issue #96: the successful identity-verification timestamp.
    "identity_verified_at DATETIME, "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "UNIQUE(token_hash), UNIQUE(id, candidate_id, exam_id), UNIQUE(id, exam_id), "
    "CHECK(failed_identity_attempts >= 0))",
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


def make_hr(db: Session, username: str, role: HRRole) -> HRUser:
    user = HRUser(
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


def make_technical(db: Session, username: str = "tech.user", password: str = PASSWORD) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(password),
        first_name="Technical User",
        last_name="",
        position="Technical Support",
        role="TechnicalSupport",
        display_name="Technical User",
    )
    db.add(user)
    db.commit()
    return user


def auth_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def technical_header(db: Session, user: HRUser) -> dict[str, str]:
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def hr_actor(db: Session, role: HRRole = HRRole.HR) -> tuple[HRUser, dict[str, str]]:
    user = make_hr(db, "actor", role)
    return user, auth_header(db, user)


def make_exam(
    db: Session,
    *,
    name: str = "20261201",
    available_from: datetime = AVAILABLE_FROM,
    available_until: datetime = AVAILABLE_UNTIL,
    created_by_hr_user_id: int = 1,
    status: ExamStatus = ExamStatus.CREATED,
) -> Exam:
    template = ExamTemplate(
        name=f"Template for {name}",
        created_by_hr_user_id=created_by_hr_user_id,
    )
    db.add(template)
    db.flush()
    exam = Exam(
        name=name,
        exam_template_id=template.id,
        duration_minutes=25,
        available_from=available_from,
        available_until=available_until,
        created_by_hr_user_id=created_by_hr_user_id,
        status=status,
    )
    db.add(exam)
    db.commit()
    return exam


def make_question(
    db: Session,
    exam: Exam,
    *,
    text_value: str = "What is 2 + 2?",
    score: int = 1,
    options: list[tuple[str, bool]] | None = None,
) -> ExamTemplateQuestion:
    if options is None:
        options = [("4", True), ("5", False)]

    position = db.query(ExamTemplateQuestion).filter_by(
        exam_template_id=exam.exam_template_id
    ).count() + 1
    question = ExamTemplateQuestion(
        exam_template_id=exam.exam_template_id,
        question_text=text_value,
        position=position,
        score=score,
    )
    db.add(question)
    db.flush()

    for position, (option_text, is_correct) in enumerate(options, start=1):
        db.add(
            ExamTemplateQuestionOption(
                exam_template_question_id=question.id,
                option_text=option_text,
                is_correct=is_correct,
                position=position,
            )
        )
    db.commit()
    return question


def invitation_url(exam_id: int) -> str:
    return f"{URL}/{exam_id}/invitations"


def payload(
    exam_id: int,
    *,
    question_ids: list[int],
    first_name: str = "Sara",
    last_name: str = "Ahmadi",
    email: str | None = "sara@example.com",
    phone: str | None = None,
) -> dict:
    body = {
        "exam_id": exam_id,
        "first_name": first_name,
        "last_name": last_name,
        "exam_template_question_ids": question_ids,
    }
    if email is not None:
        body["email"] = email
    if phone is not None:
        body["phone"] = phone
    return body


def seed_actor_and_exam(
    db: Session,
    *,
    role: HRRole = HRRole.HR,
    question_count: int = 1,
) -> tuple[dict[str, str], Exam, list[ExamTemplateQuestion]]:
    actor, headers = hr_actor(db, role)
    exam = make_exam(db, created_by_hr_user_id=actor.id)
    questions = [
        make_question(db, exam, text_value=f"Question {index}")
        for index in range(1, question_count + 1)
    ]
    return headers, exam, questions


def stored_invitation(db: Session, invitation_id: int) -> ExamInvitation:
    """A fresh read of persisted state, not the identity map of the request."""

    db.expire_all()
    return db.scalars(
        select(ExamInvitation).where(ExamInvitation.id == invitation_id)
    ).one()


# ---------------------------------------------------------------------------
# 1. Authentication
# ---------------------------------------------------------------------------


def test_unauthenticated_request_is_rejected(client, db) -> None:
    _, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id), json=payload(exam.id, question_ids=[questions[0].id])
    )

    assert response.status_code == 401
    assert response.headers.get("WWW-Authenticate") == "Bearer"
    assert db.scalar(select(ExamInvitation)) is None


def test_malformed_authorization_header_is_rejected(client, db) -> None:
    _, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers={"Authorization": "Basic not-a-bearer-token"},
    )

    assert response.status_code == 401
    assert db.scalar(select(ExamInvitation)) is None


# ---------------------------------------------------------------------------
# 2-3. Role authorization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_every_approved_hr_role_can_register_a_candidate(client, db, role) -> None:
    """All three HR roles share the same assessment-area permissions (#245, PRD p3)."""

    headers, exam, questions = seed_actor_and_exam(db, role=role)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 201
    assert response.json()["invitation_token"]


def test_technical_support_cannot_use_the_endpoint(client, db) -> None:
    """Technical Support authenticates on a separate boundary and never gets here."""

    _, exam, questions = seed_actor_and_exam(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 401
    assert db.scalar(select(ExamInvitation)) is None


# ---------------------------------------------------------------------------
# 4-6. Domain rejections
# ---------------------------------------------------------------------------


def test_unknown_exam_returns_404(client, db) -> None:
    headers, _, _ = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(999), json=payload(999, question_ids=[1]), headers=headers
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam not found"
    assert db.scalar(select(ExamInvitation)) is None


def test_candidate_identity_conflict_returns_409(client, db) -> None:
    """Email and phone resolving to different candidates is a conflict, not a merge."""

    headers, exam, questions = seed_actor_and_exam(db)
    db.add(Candidate(first_name="Sara", last_name="Ahmadi", email="sara@example.com"))
    db.add(
        Candidate(first_name="Sara", last_name="Ahmadi", phone="+989121234567")
    )
    db.commit()

    response = client.post(
        invitation_url(exam.id),
        json=payload(
            exam.id,
            question_ids=[questions[0].id],
            email="sara@example.com",
            phone="+989121234567",
        ),
        headers=headers,
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Candidate identity conflict"
    assert db.scalar(select(ExamInvitation)) is None


def test_name_mismatch_on_known_contact_is_a_conflict(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)
    db.add(Candidate(first_name="Other", last_name="Person", email="sara@example.com"))
    db.commit()

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 409
    assert db.scalar(select(ExamInvitation)) is None


def test_empty_question_selection_is_rejected(client, db) -> None:
    headers, exam, _ = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


def test_duplicate_question_ids_are_rejected(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id, questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


def test_nonexistent_question_id_is_rejected(client, db) -> None:
    headers, exam, _ = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[999]),
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Candidate registration request is invalid"
    assert db.scalar(select(ExamInvitation)) is None


def test_question_from_another_template_is_rejected(client, db) -> None:
    headers, exam, _ = seed_actor_and_exam(db)
    other = make_exam(db, name="20261202", created_by_hr_user_id=1)
    other_question = make_question(db, other, text_value="Other exam question")

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[other_question.id]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


def test_invalid_question_snapshot_is_rejected(client, db) -> None:
    """A question with no correct option fails the Issue #80 snapshot validation."""

    headers, exam, _ = seed_actor_and_exam(db)
    broken = make_question(
        db, exam, text_value="No correct option", options=[("a", False), ("b", False)]
    )

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[broken.id]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


def test_registration_without_any_contact_identifier_is_rejected(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(
            exam.id, question_ids=[questions[0].id], email=None, phone=None
        ),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


# ---------------------------------------------------------------------------
# 7-9. Success contract and token secrecy
# ---------------------------------------------------------------------------


def test_valid_registration_returns_201_with_a_token(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 201
    body = response.json()
    assert body["exam_id"] == exam.id
    assert body["candidate_name"] == "Sara Ahmadi"
    assert body["candidate_reused"] is False
    assert isinstance(body["invitation_token"], str)
    assert body["invitation_token"]


def test_returned_token_matches_the_stored_digest(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    body = response.json()
    invitation = stored_invitation(db, body["invitation_id"])
    assert invitation.token_hash == token_digest(body["invitation_token"])
    # The digest itself is never exposed in the response.
    assert invitation.token_hash not in response.text


def test_raw_token_is_never_persisted(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    raw_token = response.json()["invitation_token"]
    invitation = stored_invitation(db, response.json()["invitation_id"])
    # No column on the invitation holds the raw token.
    for column in ExamInvitation.__table__.columns:
        assert raw_token not in str(getattr(invitation, column.name))


def test_response_carries_no_composed_url(client, db) -> None:
    """The Backend composes no link: no approved candidate route or base exists."""

    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    body = response.json()
    assert "invitation_url" not in body
    assert "http://" not in response.text and "https://" not in response.text


def test_raw_token_never_appears_in_logs(client, db, caplog) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    with caplog.at_level(logging.DEBUG):
        response = client.post(
            invitation_url(exam.id),
            json=payload(exam.id, question_ids=[questions[0].id]),
            headers=headers,
        )

    raw_token = response.json()["invitation_token"]
    assert raw_token not in caplog.text
    assert token_digest(raw_token) not in caplog.text


def test_raw_token_never_appears_in_an_error_response(client, db) -> None:
    """A rejected registration must not echo the token it never issued."""

    headers, exam, _ = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[999]),
        headers=headers,
    )

    assert response.status_code == 422
    assert "invitation_token" not in response.text


def test_successful_registration_persists_selection_and_candidate(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db, question_count=2)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id, questions[1].id]),
        headers=headers,
    )

    assert response.status_code == 201
    invitation_id = response.json()["invitation_id"]
    snapshots = db.scalars(
        select(ExamQuestion).where(
            ExamQuestion.exam_invitation_id == invitation_id
        )
    ).all()
    assert {row.text for row in snapshots} == {
        questions[0].question_text,
        questions[1].question_text,
    }
    assert len({row.id for row in snapshots}) == 2
    assert db.scalar(select(Candidate).where(Candidate.email == "sara@example.com"))


def test_each_registration_creates_an_independent_invitation(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)
    body = payload(exam.id, question_ids=[questions[0].id])

    first = client.post(invitation_url(exam.id), json=body, headers=headers)
    second = client.post(invitation_url(exam.id), json=body, headers=headers)

    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["invitation_id"] != second.json()["invitation_id"]
    assert first.json()["invitation_token"] != second.json()["invitation_token"]
    assert second.json()["candidate_reused"] is True


def test_registration_is_allowed_while_the_exam_is_created(client, db) -> None:
    """PRD 5.1 steps 5-7 register candidates before publication; no status gate."""

    headers, exam, questions = seed_actor_and_exam(db)
    assert exam.status is ExamStatus.CREATED

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 201


# ---------------------------------------------------------------------------
# 11. Invitation expiry
# ---------------------------------------------------------------------------


def test_expires_at_equals_the_exam_available_until(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    invitation = stored_invitation(db, response.json()["invitation_id"])
    # SQLite stores DateTime(timezone=True) without tzinfo; compare in UTC.
    assert invitation.expires_at == AVAILABLE_UNTIL.replace(tzinfo=None)


def test_expires_at_tracks_a_different_exam_window(client, db) -> None:
    """The expiry is the target exam's own window, not a fixed or global value."""

    actor, headers = hr_actor(db)
    other_until = AVAILABLE_UNTIL + timedelta(days=30)
    exam = make_exam(
        db,
        name="20261215",
        available_from=AVAILABLE_FROM + timedelta(days=30),
        available_until=other_until,
        created_by_hr_user_id=actor.id,
    )
    question = make_question(db, exam)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[question.id]),
        headers=headers,
    )

    invitation = stored_invitation(db, response.json()["invitation_id"])
    assert invitation.expires_at == other_until.replace(tzinfo=None)
    assert invitation.expires_at != AVAILABLE_UNTIL.replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 12. Path versus body exam id
# ---------------------------------------------------------------------------


def test_body_exam_id_mismatch_returns_422_and_creates_nothing(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)
    other = make_exam(db, name="20261202", created_by_hr_user_id=1)
    other_question = make_question(db, other, text_value="Other exam question")

    response = client.post(
        invitation_url(exam.id),
        json=payload(other.id, question_ids=[other_question.id]),
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json()["detail"] == "Exam id in the request body does not match the path"
    assert db.scalar(select(ExamInvitation)) is None
    assert db.scalar(select(Candidate)) is None


def test_body_exam_id_mismatch_does_not_fall_back_to_the_path_exam(client, db) -> None:
    """A mismatched body must not silently register against the path exam."""

    headers, exam, questions = seed_actor_and_exam(db)
    other = make_exam(db, name="20261202", created_by_hr_user_id=1)

    response = client.post(
        invitation_url(exam.id),
        json=payload(other.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


# ---------------------------------------------------------------------------
# 13-15. Atomicity, rollback, and transaction ownership
# ---------------------------------------------------------------------------


def test_token_allocation_failure_returns_503_and_creates_nothing(
    client, db, monkeypatch
) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    monkeypatch.setattr(exams_module, "register_candidate_for_exam", _raise_token_error)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 503
    assert response.json()["detail"] == "Invitation could not be created"
    assert db.scalar(select(ExamInvitation)) is None
    assert db.scalar(select(Candidate)) is None


def _raise_token_error(*_args, **_kwargs):
    raise InvitationTokenUnavailableError()


def test_persistence_failure_returns_500_and_creates_nothing(
    client, db, monkeypatch
) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    def failing(*_args, **_kwargs):
        raise SQLAlchemyError("simulated persistence failure")

    monkeypatch.setattr(exams_module, "register_candidate_for_exam", failing)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 500
    assert response.json()["detail"] == "Candidate could not be registered"
    # No SQL, driver text, or exception message reaches the client.
    assert "simulated persistence failure" not in response.text
    assert db.scalar(select(ExamInvitation)) is None


def test_commit_failure_rolls_back_and_does_not_report_success(
    client, db, monkeypatch
) -> None:
    """A failed commit must not return 201 and must leave no persisted rows."""

    headers, exam, questions = seed_actor_and_exam(db)

    def failing_commit():
        raise SQLAlchemyError("simulated commit failure")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 500
    assert "invitation_token" not in response.text
    assert "simulated commit failure" not in response.text


def test_service_does_not_commit_independently(client, db, monkeypatch) -> None:
    """The route owns the commit; the service must not commit on its own."""

    headers, exam, questions = seed_actor_and_exam(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    assert response.status_code == 201
    # Exactly one commit for the whole request: the route's, not the service's.
    assert commits["count"] == 1


def test_failed_registration_leaves_no_partial_records(client, db) -> None:
    headers, exam, _ = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[999]),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None
    assert db.scalar(select(ExamQuestion)) is None
    assert db.scalar(select(Candidate)) is None


# ---------------------------------------------------------------------------
# Phone normalization through the API boundary
# ---------------------------------------------------------------------------


def test_national_and_international_phone_forms_reuse_one_candidate(client, db) -> None:
    """Equivalent phone forms must not create duplicate candidates (#80)."""

    headers, exam, questions = seed_actor_and_exam(db)
    question_ids = [questions[0].id]

    first = client.post(
        invitation_url(exam.id),
        json={
            **payload(exam.id, question_ids=question_ids, email=None, phone="09121234567"),
            "phone_region": "IR",
        },
        headers=headers,
    )
    second = client.post(
        invitation_url(exam.id),
        json=payload(
            exam.id, question_ids=question_ids, email=None, phone="+989121234567"
        ),
        headers=headers,
    )

    assert first.status_code == 201 and second.status_code == 201
    assert second.json()["candidate_reused"] is True
    assert len(db.scalars(select(Candidate)).all()) == 1


def test_ambiguous_national_phone_without_region_is_rejected(client, db) -> None:
    """No country prefix is guessed when the region is unknown (#80, #79)."""

    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(
            exam.id, question_ids=[questions[0].id], email=None, phone="09121234567"
        ),
        headers=headers,
    )

    assert response.status_code == 422
    assert db.scalar(select(ExamInvitation)) is None


# ---------------------------------------------------------------------------
# Response contract boundaries
# ---------------------------------------------------------------------------


def test_response_exposes_no_candidate_id_or_code(client, db) -> None:
    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    body = response.json()
    assert "candidate_id" not in body
    assert "candidate_code" not in body


def test_response_exposes_no_question_or_answer_data(client, db) -> None:
    """NFR-08/FR-13: no question text, option text, score, or key in the response."""

    headers, exam, questions = seed_actor_and_exam(db)

    response = client.post(
        invitation_url(exam.id),
        json=payload(exam.id, question_ids=[questions[0].id]),
        headers=headers,
    )

    text = response.text
    assert "What is 2 + 2?" not in text
    assert "is_correct" not in text
    assert "score" not in text
