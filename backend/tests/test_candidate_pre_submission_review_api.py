"""Issue #149 API tests using only an isolated in-memory SQLite database."""

import logging
import os
from datetime import datetime, timedelta, timezone

import pytest

# The application reads DATABASE_URL during import. Its engine is not used by
# this suite; every request is overridden to a separate in-memory SQLite engine.
_ORIGINAL_DATABASE_URL = os.environ.get("DATABASE_URL")
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import Column, MetaData, Table, create_engine, event, insert
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.database.connection import get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptQuestionOrder,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRDecision,
    InvitationStatus,
)
from app.api.v1 import candidates as candidate_api  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.candidate_reentry import hash_session_id  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402

if _ORIGINAL_DATABASE_URL is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _ORIGINAL_DATABASE_URL

ENDPOINT = "/api/v1/candidates/pre-submission-review"
TEST_SESSION_ID = "00000000-0000-0000-0000-000000000001"
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
NOT_AVAILABLE_DETAIL = "Pre-submission review is not available for this invitation"
FAILED_DETAIL = "Pre-submission review could not be retrieved"
ALLOWED_RESPONSE_FIELDS = {
    "total_questions",
    "answered_questions",
    "unanswered_questions",
}


def _sqlite_table(model, metadata):
    """Create a test-only table shape without production constraints or DDL."""

    columns = [
        Column(
            column.name,
            INTEGER() if column.primary_key else column.type,
            primary_key=column.primary_key,
            nullable=column.nullable,
            default=column.default,
            server_default=column.server_default,
        )
        for column in model.__table__.columns
    ]
    return Table(model.__tablename__, metadata, *columns)


@pytest.fixture
def isolated_database():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    assert engine.url.get_backend_name() == "sqlite"
    assert engine.url.database in (None, "", ":memory:")
    metadata = MetaData()
    for model in (
        AssessmentAttempt,
        AttemptQuestionOrder,
        Candidate,
        CandidateAnswer,
        Exam,
        ExamInvitation,
    ):
        _sqlite_table(model, metadata)
    metadata.create_all(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(isolated_database):
    with Session(isolated_database, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def client(db, isolated_database, monkeypatch):
    from app.database import connection

    monkeypatch.setattr(app, "dependency_overrides", {})

    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    assert db.get_bind() is isolated_database
    assert db.get_bind() is not connection.engine
    assert db.get_bind().url.get_backend_name() == "sqlite"
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)
    yield TestClient(app)
    app.dependency_overrides.clear()


def seed_world(
    db,
    *,
    attempt_id=1,
    question_count=3,
    answered_indices=(),
    cleared_indices=(),
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    deadline_at=None,
    create_attempt=True,
    token=None,
):
    token = token or generate_invitation_token()
    candidate_id = 100 + attempt_id
    exam_id = 200 + attempt_id
    invitation_id = 300 + attempt_id
    now = NOW
    deadline = deadline_at or NOW + timedelta(minutes=20)
    exam_name = f"Private exam {attempt_id}"

    db.execute(
        insert(Candidate.__table__).values(
            id=candidate_id,
            first_name=f"Candidate{attempt_id}",
            last_name="Private",
            email=f"candidate{attempt_id}@example.test",
            phone=f"+1000000{attempt_id}",
        )
    )
    db.execute(
        insert(Exam.__table__).values(
            id=exam_id,
            name=exam_name,
            exam_template_id=None,
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=900 + attempt_id,
        )
    )
    db.execute(
        insert(ExamInvitation.__table__).values(
            id=invitation_id,
            candidate_id=candidate_id,
            exam_id=exam_id,
            token_hash=hash_invitation_token(token),
            status=InvitationStatus.ACCEPTED,
            created_at=NOW - DAY,
            expires_at=NOW + DAY,
            failed_identity_attempts=0,
            identity_locked_until=None,
            identity_verified_at=NOW - DAY,
        )
    )

    question_ids = [attempt_id * 1000 + index for index in range(1, question_count + 1)]
    if create_attempt:
        db.execute(
            insert(AssessmentAttempt.__table__).values(
                id=attempt_id,
                exam_id=exam_id,
                candidate_id=candidate_id,
                exam_invitation_id=invitation_id,
                status=status,
                created_at=NOW - DAY,
                started_at=NOW - timedelta(minutes=10),
                completed_at=None,
                deadline_at=deadline,
                current_question_position=position,
                official_score=9876.54,
                max_score=12345.67,
                hr_decision=HRDecision.REJECTED,
                hr_decided_by_id=700 + attempt_id,
                hr_decision_updated_at=NOW - DAY,
                active_session_id_hash=hash_session_id(TEST_SESSION_ID),
                session_generation=1,
            )
        )
        for index, question_id in enumerate(question_ids, start=1):
            db.execute(
                insert(AttemptQuestionOrder.__table__).values(
                    id=attempt_id * 100 + index,
                    attempt_id=attempt_id,
                    exam_invitation_id=invitation_id,
                    exam_question_id=question_id,
                    position=index,
                )
            )
        answer_rows = []
        for index in sorted(set(answered_indices) | set(cleared_indices)):
            question_id = question_ids[index]
            answer_rows.append(
                {
                    "id": attempt_id * 1000 + index + 1,
                    "attempt_id": attempt_id,
                    "exam_question_id": question_id,
                    "selected_option_id": (
                        None
                        if index in cleared_indices
                        else 900000 + question_id
                    ),
                    "submitted_at": now,
                }
            )
        if answer_rows:
            db.execute(insert(CandidateAnswer.__table__), answer_rows)

    return {
        "attempt_id": attempt_id,
        "candidate_id": candidate_id,
        "exam_id": exam_id,
        "invitation_id": invitation_id,
        "token": token,
        "question_ids": question_ids,
        "exam_name": exam_name,
    }


def post_review(client, token, **extra_fields):
    return client.post(ENDPOINT, json={"token": token, "session_id": TEST_SESSION_ID, "session_generation": 1, **extra_fields})


def test_valid_token_and_fully_answered_attempt_return_exact_counts(client, db):
    world = seed_world(db, answered_indices=(0, 1, 2))

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert response.json() == {
        "total_questions": 3,
        "answered_questions": 3,
        "unanswered_questions": 0,
    }


def test_partially_answered_attempt_returns_remaining_count(client, db):
    world = seed_world(db, answered_indices=(1,))

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert response.json() == {
        "total_questions": 3,
        "answered_questions": 1,
        "unanswered_questions": 2,
    }


def test_attempt_without_answers_counts_every_ordered_question_unanswered(client, db):
    world = seed_world(db)

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert response.json() == {
        "total_questions": 3,
        "answered_questions": 0,
        "unanswered_questions": 3,
    }


def test_unvisited_questions_are_included_as_unanswered(client, db):
    world = seed_world(db, question_count=4, position=1, answered_indices=(0,))

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert response.json() == {
        "total_questions": 4,
        "answered_questions": 1,
        "unanswered_questions": 3,
    }


def test_cleared_answer_is_reported_as_unanswered(client, db):
    world = seed_world(db, cleared_indices=(0,))

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert response.json()["answered_questions"] == 0
    assert response.json()["unanswered_questions"] == 3


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_non_in_progress_attempts_receive_the_same_generic_conflict(
    client, db, status
):
    world = seed_world(db, status=status)

    response = post_review(client, world["token"])

    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE_DETAIL}


def test_expired_in_progress_attempt_receives_the_generic_conflict(client, db):
    world = seed_world(db, deadline_at=NOW - timedelta(seconds=1))

    response = post_review(client, world["token"])

    assert response.status_code == 409
    assert response.json() == {"detail": NOT_AVAILABLE_DETAIL}


def test_unknown_token_and_invitation_without_attempt_are_indistinguishable(
    client, db
):
    valid = seed_world(db)
    without_attempt = seed_world(db, attempt_id=2, create_attempt=False)

    unknown_response = post_review(client, "unknown-invalid-token")
    no_attempt_response = post_review(client, without_attempt["token"])

    assert unknown_response.status_code == no_attempt_response.status_code == 409
    assert unknown_response.json() == no_attempt_response.json() == {
        "detail": NOT_AVAILABLE_DETAIL
    }
    assert valid["token"] not in unknown_response.text


@pytest.mark.parametrize(
    "extra",
    [
        {"attempt_id": 1},
        {"candidate_id": 101},
        {"exam_id": 201},
        {"total_questions": 3},
        {"answered_questions": 3},
        {"unanswered_questions": 0},
        {"attempt_id": 1, "total_questions": 3},
    ],
)
def test_extra_identifiers_and_client_supplied_counts_are_rejected(client, db, extra):
    world = seed_world(db)

    response = post_review(client, world["token"], **extra)

    assert response.status_code == 422


def test_invitation_token_isolated_to_its_own_attempt(client, db):
    first = seed_world(db, attempt_id=1, question_count=2, answered_indices=(0,))
    seed_world(db, attempt_id=2, question_count=5, answered_indices=(0, 1, 2, 3))

    response = post_review(client, first["token"])

    assert response.status_code == 200
    assert response.json() == {
        "total_questions": 2,
        "answered_questions": 1,
        "unanswered_questions": 1,
    }


def test_response_has_only_counts_and_no_sensitive_data(client, db):
    world = seed_world(db, attempt_id=884422, answered_indices=(0,))

    response = post_review(client, world["token"])

    assert response.status_code == 200
    assert set(response.json()) == ALLOWED_RESPONSE_FIELDS
    body = response.text
    for forbidden in (
        world["token"],
        world["exam_name"],
        f"candidate{world['attempt_id']}@example.test",
        "9876.54",
        "12345.67",
        "REJECTED",
        str(world["attempt_id"]),
        str(world["candidate_id"]),
        str(world["exam_id"]),
        str(world["question_ids"][0]),
        "is_correct",
        "question_text",
    ):
        assert forbidden not in body


def test_review_does_not_mutate_attempt_or_answers(client, db, isolated_database):
    world = seed_world(db, answered_indices=(0,), cleared_indices=(1,), position=2)
    before_attempt = db.execute(
        AssessmentAttempt.__table__.select().where(
            AssessmentAttempt.id == world["attempt_id"]
        )
    ).one()
    before_answers = db.execute(
        CandidateAnswer.__table__.select()
        .where(CandidateAnswer.attempt_id == world["attempt_id"])
        .order_by(CandidateAnswer.id)
    ).all()
    writes = []

    @event.listens_for(isolated_database, "before_cursor_execute")
    def capture_writes(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    try:
        response = post_review(client, world["token"])
    finally:
        event.remove(isolated_database, "before_cursor_execute", capture_writes)

    after_attempt = db.execute(
        AssessmentAttempt.__table__.select().where(
            AssessmentAttempt.id == world["attempt_id"]
        )
    ).one()
    after_answers = db.execute(
        CandidateAnswer.__table__.select()
        .where(CandidateAnswer.attempt_id == world["attempt_id"])
        .order_by(CandidateAnswer.id)
    ).all()

    assert response.status_code == 200
    assert writes == []
    assert after_attempt == before_attempt
    assert after_answers == before_answers
    assert after_attempt.status == AttemptStatus.IN_PROGRESS.value
    assert after_attempt.current_question_position == 2
    assert after_attempt.deadline_at == (
        NOW + timedelta(minutes=20)
    ).replace(tzinfo=None)


def test_raw_token_is_absent_from_success_and_refusal_logs_and_responses(
    client, db, caplog
):
    valid = seed_world(db)
    invalid_token = "sensitive-invalid-token-should-not-leak"

    with caplog.at_level(logging.DEBUG):
        success = post_review(client, valid["token"])
        refusal = post_review(client, invalid_token)

    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert success.status_code == 200
    assert refusal.status_code == 409
    assert valid["token"] not in logs and valid["token"] not in success.text
    assert invalid_token not in logs and invalid_token not in refusal.text


def test_persistence_failure_maps_to_generic_500_without_leaking_details(
    client, db, caplog, monkeypatch
):
    world = seed_world(db)
    internal_error = f"database failure with token {world['token']}"

    def fail(*_args, **_kwargs):
        raise SQLAlchemyError(internal_error)

    monkeypatch.setattr(candidate_api, "get_candidate_pre_submission_review", fail)
    with caplog.at_level(logging.DEBUG):
        response = post_review(client, world["token"])

    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert response.status_code == 500
    assert response.json() == {"detail": FAILED_DETAIL}
    assert internal_error not in response.text
    assert world["token"] not in response.text
    assert world["token"] not in logs
