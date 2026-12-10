"""Read-only service tests for exam-scoped HR candidate listing."""

import os

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus  # noqa: E402
from app.models.exam_invitation import InvitationStatus  # noqa: E402
from app.services.exam_candidate_listing import (  # noqa: E402
    ExamCandidateSummary,
    list_exam_candidates,
)

DDL = (
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY, candidate_id INTEGER NOT NULL, exam_id INTEGER NOT NULL, "
    "token_hash VARCHAR(64) NOT NULL, status VARCHAR(16) NOT NULL, "
    "created_at DATETIME NOT NULL, expires_at DATETIME NOT NULL)",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, status VARCHAR(16) NOT NULL)",
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def seed_candidate(db, *, candidate_id, first_name, last_name, email=None, phone=None):
    db.execute(
        text(
            "INSERT INTO candidates (id, first_name, last_name, email, phone) "
            "VALUES (:id, :first_name, :last_name, :email, :phone)"
        ),
        {
            "id": candidate_id,
            "first_name": first_name,
            "last_name": last_name,
            "email": email,
            "phone": phone,
        },
    )


def seed_invitation(
    db, *, invitation_id, candidate_id, exam_id, status="Pending", created_at="2026-01-01 00:00:00"
):
    db.execute(
        text(
            "INSERT INTO exam_invitations "
            "(id, candidate_id, exam_id, token_hash, status, created_at, expires_at) "
            "VALUES (:id, :candidate_id, :exam_id, :token_hash, :status, :created_at, :expires_at)"
        ),
        {
            "id": invitation_id,
            "candidate_id": candidate_id,
            "exam_id": exam_id,
            "token_hash": f"private-token-digest-{invitation_id}",
            "status": status,
            "created_at": created_at,
            "expires_at": "2027-01-01 00:00:00",
        },
    )


def seed_attempt(db, *, attempt_id, invitation_id, candidate_id, exam_id, status):
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status)"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "invitation_id": invitation_id,
            "status": status,
        },
    )


def test_listing_scopes_to_exam_and_returns_invitation_and_attempt_statuses(db):
    seed_candidate(
        db,
        candidate_id=1,
        first_name="Sara",
        last_name="Ahmadi",
        email="sara@example.test",
        phone="+989120000001",
    )
    seed_candidate(
        db,
        candidate_id=2,
        first_name="Reza",
        last_name="Zandi",
        email="reza@example.test",
    )
    seed_candidate(
        db,
        candidate_id=3,
        first_name="Other",
        last_name="Exam",
        email="other@example.test",
    )
    seed_invitation(db, invitation_id=11, candidate_id=1, exam_id=100, status="Accepted")
    seed_invitation(db, invitation_id=12, candidate_id=2, exam_id=100)
    seed_invitation(db, invitation_id=13, candidate_id=3, exam_id=200)
    seed_attempt(
        db,
        attempt_id=21,
        invitation_id=11,
        candidate_id=1,
        exam_id=100,
        status="In Progress",
    )
    db.commit()

    result = list_exam_candidates(db, exam_id=100)

    assert result == [
        ExamCandidateSummary(
            first_name="Sara",
            last_name="Ahmadi",
            email="sara@example.test",
            phone="+989120000001",
            invitation_status=InvitationStatus.ACCEPTED,
            attempt_status=AttemptStatus.IN_PROGRESS,
        ),
        ExamCandidateSummary(
            first_name="Reza",
            last_name="Zandi",
            email="reza@example.test",
            phone=None,
            invitation_status=InvitationStatus.PENDING,
            attempt_status=None,
        ),
    ]


def test_listing_returns_empty_for_exam_without_invitations(db):
    assert list_exam_candidates(db, exam_id=404) == []


def test_listing_projects_only_permitted_fields_and_does_not_read_restricted_tables(db):
    seed_candidate(db, candidate_id=1, first_name="A", last_name="Candidate")
    seed_invitation(db, invitation_id=1, candidate_id=1, exam_id=7)
    db.commit()

    statements = []
    writes = []
    flushes = []
    commits = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
        if statement.lstrip().split(None, 1)[0].lower() != "select":
            writes.append(statement)

    @event.listens_for(db, "before_flush")
    def capture_flush(session, flush_context, instances):
        flushes.append(True)

    @event.listens_for(db, "before_commit")
    def capture_commit(session):
        commits.append(True)

    result = list_exam_candidates(db, exam_id=7)

    assert len(result) == 1
    assert set(result[0].__dataclass_fields__) == {
        "first_name",
        "last_name",
        "email",
        "phone",
        "invitation_status",
        "attempt_status",
    }
    assert all("private-token-digest" not in repr(item) for item in result)
    assert writes == []
    assert flushes == []
    assert commits == []
    read_tables = " ".join(statements)
    assert "exam_invitations" in read_tables
    assert "candidates" in read_tables
    assert "assessment_attempts" in read_tables
    assert "exam_questions" not in read_tables
    assert "exam_template_questions" not in read_tables
    assert "candidate_answers" not in read_tables
    assert "recording_metadata" not in read_tables
