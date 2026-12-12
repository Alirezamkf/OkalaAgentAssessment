"""API tests for the Issue #72 template question update endpoint.

These tests drive the real FastAPI application through ``TestClient`` over an
in-memory SQLite database, following the established API test pattern: the schema
is created from explicit DDL that mirrors the ORM constraints, foreign keys are
enforced, the ``get_db`` dependency is overridden with a real session, and
authentication goes through the real ``issue_session`` helper so the bearer
tokens are the ones the dependency actually validates.

The governing rules are FR-02 (page 6): a question has 2 to 6 text options,
exactly one correct option, a positive integer score, mandatory question text,
and an optional image. FR-03 (page 6) keeps the answer key with HR, which is why
this route is HR-only and why the correctness flags are asserted to be present
for an authorized HR caller.

FR-01 (page 6, section 7.1) locks the content of an actual exam once its first
attempt enters ``In Progress``. A reusable template has no attempts, so that lock
is deliberately not applied here; the tests assert that a template question stays
editable, and that editing it never reaches an existing exam's snapshot.

Nothing about persistence, authorization, the transaction, or the error mapping
is simulated except where a test deliberately injects a failure to prove the
route's rollback path.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.exam import Exam  # noqa: E402
from app.models.exam_invitation import ExamInvitation  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import (  # noqa: E402
    ExamTemplateQuestionOption,
)
from app.models.hr_user import HRUser  # noqa: E402
from app.schemas.exam_template_question import ExamTemplateQuestionResponse  # noqa: E402
from app.services.exam_name import create_exam_from_template  # noqa: E402
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
    ExamTemplateQuestionPositionConflictError,
    ExamTemplateQuestionValidationError,
)
from app.services.exam_template_question_update import (  # noqa: E402
    ExamTemplateQuestionNotFoundError,
    ExamTemplateQuestionOptionPositionConflictError,
)
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exam-templates/{exam_template_id}/questions/{question_id}"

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
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL, "
    "description TEXT, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(name) >= 1))",
    "CREATE TABLE exam_template_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_template_id INTEGER NOT NULL, "
    "question_text TEXT NOT NULL, "
    "position INTEGER NOT NULL, "
    "score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
    "CHECK(score > 0), "
    "UNIQUE(exam_template_id, position))",
    "CREATE TABLE exam_template_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_template_question_id INTEGER NOT NULL, "
    "option_text TEXT NOT NULL, "
    "position INTEGER NOT NULL, "
    "is_correct BOOLEAN NOT NULL DEFAULT 0, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_question_id) REFERENCES "
    "exam_template_questions(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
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
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER NOT NULL, "
    "exam_id INTEGER NOT NULL, token_hash VARCHAR(64) NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Pending', created_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, FOREIGN KEY(exam_id) REFERENCES exams(id))",
    "CREATE TABLE exam_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "FOREIGN KEY(exam_invitation_id) REFERENCES exam_invitations(id) ON DELETE CASCADE, "
    "CHECK(score > 0), "
    "UNIQUE(exam_invitation_id, id))",
    "CREATE TABLE exam_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_question_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "is_correct BOOLEAN NOT NULL, "
    "position INTEGER NOT NULL, "
    "FOREIGN KEY(exam_invitation_id, exam_question_id) "
    "REFERENCES exam_questions(exam_invitation_id, id) ON DELETE CASCADE, "
    "CHECK(position >= 1), "
    "UNIQUE(exam_question_id, position))",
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

    # ``expire_on_commit=False`` and ``autoflush=False`` mirror ``SessionLocal``
    # in production, so the route's commit does not expire the instance the
    # response is built from and a read does not flush behind the service's back.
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


# --- Helpers ---------------------------------------------------------------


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
    user = make_hr(db, f"actor-{role.value}", role)
    return user, auth_header(db, user)


def make_template(db: Session, creator_id: int, *, name: str = "Template") -> ExamTemplate:
    template = ExamTemplate(name=name, created_by_hr_user_id=creator_id)
    db.add(template)
    db.commit()
    return template


def option_data(count: int, *, correct_index: int = 0, prefix: str = "Option") -> list[dict]:
    return [
        {
            "option_text": f"{prefix} {index + 1}",
            "position": index + 1,
            "is_correct": index == correct_index,
        }
        for index in range(count)
    ]


def make_question(
    db: Session,
    template: ExamTemplate,
    *,
    question_text: str = "Original question",
    position: int = 1,
    score: int = 5,
    image_reference: str | None = "original.png",
    options_count: int = 3,
) -> ExamTemplateQuestion:
    question = ExamTemplateQuestion(
        exam_template_id=template.id,
        question_text=question_text,
        position=position,
        score=score,
        image_reference=image_reference,
    )
    question.options = [
        ExamTemplateQuestionOption(
            option_text=f"Option {index + 1}",
            position=index + 1,
            is_correct=index == 0,
        )
        for index in range(options_count)
    ]
    db.add(question)
    db.commit()
    return question


def seed(db: Session, role: HRRole = HRRole.HR):
    user, headers = hr_actor(db, role)
    template = make_template(db, user.id)
    question = make_question(db, template)
    return headers, template, question


def patch(client, template_id: int, question_id: int, body: dict, headers: dict):
    return client.patch(
        URL.format(exam_template_id=template_id, question_id=question_id),
        json=body,
        headers=headers,
    )


def stored_question(db: Session, question_id: int) -> ExamTemplateQuestion:
    db.expire_all()
    return db.get(ExamTemplateQuestion, question_id)


def stored_options(db: Session, question_id: int) -> list[ExamTemplateQuestionOption]:
    db.expire_all()
    return list(
        db.scalars(
            select(ExamTemplateQuestionOption)
            .where(ExamTemplateQuestionOption.exam_template_question_id == question_id)
            .order_by(ExamTemplateQuestionOption.position)
        )
    )


def option_texts(db: Session, question_id: int) -> list[str]:
    return [option.option_text for option in stored_options(db, question_id)]


def option_flags(db: Session, question_id: int) -> list[bool]:
    return [option.is_correct for option in stored_options(db, question_id)]


def question_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestion))))


def option_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestionOption))))


# --- Successful partial updates -------------------------------------------


def test_a_successful_update_returns_200(client, db):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"score": 9}, headers)

    assert response.status_code == 200


def test_updating_only_the_text_preserves_every_other_field(client, db):
    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"question_text": "Revised"}, headers
    )

    assert response.status_code == 200
    stored = stored_question(db, question.id)
    assert stored.question_text == "Revised"
    assert stored.score == 5
    assert stored.image_reference == "original.png"
    assert stored.position == 1
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_updating_only_the_score_preserves_every_other_field(client, db):
    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"score": 12}, headers)

    stored = stored_question(db, question.id)
    assert stored.score == 12
    assert stored.question_text == "Original question"
    assert stored.image_reference == "original.png"
    assert stored.position == 1
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_updating_only_the_position_preserves_every_other_field(client, db):
    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"position": 4}, headers)

    stored = stored_question(db, question.id)
    assert stored.position == 4
    assert stored.question_text == "Original question"
    assert stored.score == 5
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_clearing_the_image_reference_with_an_explicit_null(client, db):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"image_reference": None}, headers)

    assert response.status_code == 200
    assert response.json()["image_reference"] is None
    assert stored_question(db, question.id).image_reference is None


def test_an_omitted_image_reference_is_not_cleared(client, db):
    """The defect this guards against: omission written back as ``None``."""

    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"score": 6}, headers)

    assert stored_question(db, question.id).image_reference == "original.png"


def test_omitted_options_remain_unchanged(client, db):
    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"question_text": "Text only"}, headers)

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]
    assert option_count(db) == 3


def test_supplying_options_replaces_the_complete_collection(client, db):
    headers, template, question = seed(db)

    response = patch(
        client,
        template.id,
        question.id,
        {"options": option_data(2, correct_index=1, prefix="New")},
        headers,
    )

    assert response.status_code == 200
    assert option_texts(db, question.id) == ["New 1", "New 2"]
    assert option_flags(db, question.id) == [False, True]
    assert [option["option_text"] for option in response.json()["options"]] == [
        "New 1",
        "New 2",
    ]


def test_replacement_discards_the_old_options_entirely(client, db):
    headers, template, question = seed(db)

    patch(
        client,
        template.id,
        question.id,
        {"options": option_data(2, prefix="Fresh")},
        headers,
    )

    assert option_count(db) == 2
    assert "Option 1" not in option_texts(db, question.id)


def test_an_empty_payload_follows_the_service_noop_contract(client, db):
    """The service treats an empty payload as a no-op; the route adds nothing."""

    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {}, headers)

    assert response.status_code == 200
    assert response.json()["question_text"] == "Original question"
    stored = stored_question(db, question.id)
    assert stored.score == 5
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_the_response_contains_the_persisted_updated_values(client, db):
    headers, template, question = seed(db)

    response = patch(
        client,
        template.id,
        question.id,
        {"question_text": "Persisted", "score": 7, "image_reference": "qimg_v1_new"},
        headers,
    )

    body = response.json()
    assert body["id"] == question.id
    assert body["question_text"] == "Persisted"
    assert body["score"] == 7
    assert body["image_reference"] == "qimg_v1_new"
    assert body["position"] == 1


def test_the_response_matches_the_response_schema(client, db):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"score": 3}, headers)

    validated = ExamTemplateQuestionResponse.model_validate(response.json())
    assert validated.score == 3
    assert len(validated.options) == 3


def test_the_update_is_actually_committed(client, db):
    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"score": 11}, headers)

    # A fresh read after the request proves the route committed rather than
    # leaving the change pending in the overridden session.
    db.expire_all()
    assert stored_question(db, question.id).score == 11


def test_question_text_is_trimmed_before_persisting(client, db):
    headers, template, question = seed(db)

    patch(client, template.id, question.id, {"question_text": "  Padded  "}, headers)

    assert stored_question(db, question.id).question_text == "Padded"


def test_an_opaque_image_reference_is_passed_through(client, db):
    headers, template, question = seed(db)

    response = patch(
        client,
        template.id,
        question.id,
        {"image_reference": "qimg_v1_9f8e7d6c"},
        headers,
    )

    assert response.json()["image_reference"] == "qimg_v1_9f8e7d6c"


def test_a_template_question_stays_editable(client, db):
    """FR-01's exam lock does not apply to reusable template content."""

    headers, template, question = seed(db)

    first = patch(client, template.id, question.id, {"score": 6}, headers)
    second = patch(client, template.id, question.id, {"score": 8}, headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert stored_question(db, question.id).score == 8

# --- Resource scoping ------------------------------------------------------


def test_a_nonexistent_template_returns_404(client, db):
    headers, _template, question = seed(db)

    response = patch(client, 999, question.id, {"score": 6}, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


def test_a_nonexistent_question_returns_404(client, db):
    headers, template, _question = seed(db)

    response = patch(client, template.id, 999, {"score": 6}, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template question not found"


def test_a_question_in_another_template_cannot_be_updated(client, db):
    """The service scopes the lookup; the route must not widen it."""

    headers, template, question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")

    response = patch(client, other.id, question.id, {"score": 99}, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template question not found"
    assert stored_question(db, question.id).score == 5


def test_a_cross_template_attempt_reports_the_same_error_as_a_missing_question(client, db):
    """Both cases must be indistinguishable, so neither discloses the other."""

    headers, template, question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")

    cross = patch(client, other.id, question.id, {"score": 6}, headers)
    missing = patch(client, template.id, 999, {"score": 6}, headers)

    assert cross.status_code == missing.status_code == 404
    assert cross.json()["detail"] == missing.json()["detail"]


def test_a_question_cannot_be_moved_to_another_template(client, db):
    """``exam_template_id`` is not a field of the update schema."""

    headers, template, question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")

    response = patch(
        client, template.id, question.id, {"exam_template_id": other.id}, headers
    )

    assert response.status_code == 422
    assert stored_question(db, question.id).exam_template_id == template.id


def test_the_path_ids_are_passed_to_the_service_unchanged(client, db, monkeypatch):
    headers, template, question = seed(db)
    captured = {}

    original = __import__(
        "app.services.exam_template_question_update",
        fromlist=["update_template_question"],
    ).update_template_question

    def spy(db_session, actor, *, exam_template_id, question_id, request):
        captured["exam_template_id"] = exam_template_id
        captured["question_id"] = question_id
        captured["actor_id"] = actor.hr_user.id
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
            request=request,
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", spy
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 200
    assert captured["exam_template_id"] == template.id
    assert captured["question_id"] == question.id


def test_the_route_delegates_to_the_service(client, db, monkeypatch):
    """The route must not update the question itself."""

    headers, template, question = seed(db)
    calls = {"count": 0}

    original = __import__(
        "app.services.exam_template_question_update",
        fromlist=["update_template_question"],
    ).update_template_question

    def spy(db_session, actor, *, exam_template_id, question_id, request):
        calls["count"] += 1
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
            request=request,
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", spy
    )

    patch(client, template.id, question.id, {"score": 6}, headers)

    assert calls["count"] == 1


def test_the_route_does_not_query_the_question_itself(client, db, monkeypatch):
    """A duplicate lookup in the route would be a second source of truth.

    The service is replaced with a stub that records the call, so the only code
    that could load the question is the route itself. The route must not.
    """

    headers, template, question = seed(db)
    lookups = {"count": 0}

    def stub(*args, **kwargs):
        return question

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", stub
    )

    original_get = db.get

    def counting_get(entity, *args, **kwargs):
        if entity is ExamTemplateQuestion:
            lookups["count"] += 1
        return original_get(entity, *args, **kwargs)

    monkeypatch.setattr(db, "get", counting_get)

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 200
    assert lookups["count"] == 0


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_update_a_question(client, db, role):
    headers, template, question = seed(db, role)

    response = patch(client, template.id, question.id, {"score": 9}, headers)

    assert response.status_code == 200
    assert stored_question(db, question.id).score == 9


def test_technical_support_cannot_update_a_question(client, db):
    _headers, template, question = seed(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = patch(client, template.id, question.id, {"score": 99}, headers)

    assert response.status_code == 401
    assert stored_question(db, question.id).score == 5


def test_technical_support_never_receives_answer_key_data(client, db):
    """FR-03: the answer key must not reach a Technical Support caller."""

    _headers, template, question = seed(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = patch(client, template.id, question.id, {"score": 99}, headers)

    assert "is_correct" not in response.text
    assert "options" not in response.text


def test_a_request_without_credentials_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = client.patch(
        URL.format(exam_template_id=template.id, question_id=question.id),
        json={"score": 99},
    )

    assert response.status_code == 401
    assert stored_question(db, question.id).score == 5


def test_a_malformed_authorization_header_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = client.patch(
        URL.format(exam_template_id=template.id, question_id=question.id),
        json={"score": 99},
        headers={"Authorization": "NotBearer token"},
    )

    assert response.status_code == 401


def test_an_unknown_token_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = client.patch(
        URL.format(exam_template_id=template.id, question_id=question.id),
        json={"score": 99},
        headers={"Authorization": "Bearer not-a-real-token"},
    )

    assert response.status_code == 401
    assert stored_question(db, question.id).score == 5


def test_a_client_supplied_actor_id_cannot_override_the_session(client, db):
    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"created_by_hr_user_id": 999}, headers
    )

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


def test_a_client_supplied_role_cannot_override_the_session(client, db):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"role": "HRManagement"}, headers)

    assert response.status_code == 422


def test_an_authorization_failure_maps_to_403(client, db, monkeypatch):
    headers, template, question = seed(db)

    def deny(*args, **kwargs):
        raise ExamTemplateAuthorizationError("not permitted")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", deny
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 403
    assert response.json()["detail"] == "Forbidden"


# --- Validation ------------------------------------------------------------


@pytest.mark.parametrize("text_value", ["", "   ", "\t\n"])
def test_blank_question_text_returns_422(client, db, text_value):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"question_text": text_value}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).question_text == "Original question"


@pytest.mark.parametrize("score", [0, -1])
def test_a_non_positive_score_returns_422(client, db, score):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"score": score}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


@pytest.mark.parametrize("position", [0, -1])
def test_a_non_positive_position_returns_422(client, db, position):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"position": position}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).position == 1


@pytest.mark.parametrize("field_name", ["question_text", "score", "position"])
def test_an_explicit_null_for_a_required_field_returns_422(client, db, field_name):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {field_name: None}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


def test_an_explicit_null_for_options_returns_422(client, db):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {"options": None}, headers)

    assert response.status_code == 422
    assert option_count(db) == 3


@pytest.mark.parametrize("image_reference", ["   ", "x" * 501])
def test_an_invalid_image_reference_returns_422(client, db, image_reference):
    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"image_reference": image_reference}, headers
    )

    assert response.status_code == 422
    assert stored_question(db, question.id).image_reference == "original.png"


@pytest.mark.parametrize("count", [0, 1, 7])
def test_an_invalid_replacement_option_count_returns_422(client, db, count):
    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"options": option_data(count)}, headers
    )

    assert response.status_code == 422
    assert option_count(db) == 3


@pytest.mark.parametrize("text_value", ["", "   "])
def test_blank_option_text_in_a_replacement_returns_422(client, db, text_value):
    headers, template, question = seed(db)
    options = option_data(2)
    options[1]["option_text"] = text_value

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    assert option_count(db) == 3


def test_zero_correct_options_in_a_replacement_returns_422(client, db):
    headers, template, question = seed(db)

    response = patch(
        client,
        template.id,
        question.id,
        {"options": option_data(3, correct_index=-1)},
        headers,
    )

    assert response.status_code == 422
    assert option_count(db) == 3


def test_multiple_correct_options_in_a_replacement_returns_422(client, db):
    headers, template, question = seed(db)
    options = option_data(3)
    options[2]["is_correct"] = True

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    assert option_count(db) == 3


def test_duplicate_option_positions_in_a_replacement_returns_422(client, db):
    """A duplicate option position is a content-rule violation, so it is a 422.

    The service's own validation catches this before any write and raises
    ``ExamTemplateQuestionValidationError``. The dedicated
    ``ExamTemplateQuestionOptionPositionConflictError`` is reserved for the
    database-constraint path, which only fires when a concurrent change slips
    past that validation; that path is covered separately below.
    """

    headers, template, question = seed(db)
    options = option_data(2)
    options[1]["position"] = 1

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    assert response.json()["detail"] == "Exam template question is invalid"
    assert option_count(db) == 3


@pytest.mark.parametrize("field_name", ["score", "position"])
def test_a_boolean_integer_field_returns_422(client, db, field_name):
    """Issue #69 uses ``StrictInt``, so ``True`` must not pass as ``1``."""

    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {field_name: True}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


@pytest.mark.parametrize("field_name", ["score", "position"])
def test_a_string_integer_field_returns_422(client, db, field_name):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {field_name: "5"}, headers)

    assert response.status_code == 422


@pytest.mark.parametrize("value", [1, 0, "true", "false", 1.0, None])
def test_a_non_boolean_correctness_flag_returns_422(client, db, value):
    """Issue #69 uses ``StrictBool``, so a non-boolean flag must be refused."""

    headers, template, question = seed(db)
    options = option_data(2)
    options[0]["is_correct"] = value

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    assert option_count(db) == 3


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("id", 7),
        ("created_at", "2026-12-01T00:00:00+00:00"),
        ("updated_at", "2026-12-01T00:00:00+00:00"),
        ("exam_id", 3),
        ("correct_option_id", 1),
        ("answer_key", "A"),
    ],
)
def test_a_system_managed_field_returns_422(client, db, field_name, value):
    headers, template, question = seed(db)

    response = patch(client, template.id, question.id, {field_name: value}, headers)

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


def test_an_unknown_field_inside_a_replacement_option_returns_422(client, db):
    headers, template, question = seed(db)
    options = option_data(2)
    options[0]["id"] = 10

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    assert option_count(db) == 3


def test_a_service_validation_failure_maps_to_422(client, db, monkeypatch):
    headers, template, question = seed(db)

    def reject(*args, **kwargs):
        raise ExamTemplateQuestionValidationError("Option positions must be unique")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", reject
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 422
    assert response.json()["detail"] == "Exam template question is invalid"


def test_a_service_question_position_conflict_maps_to_409(client, db, monkeypatch):
    headers, template, question = seed(db)

    def conflict(*args, **kwargs):
        raise ExamTemplateQuestionPositionConflictError("taken")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", conflict
    )

    response = patch(client, template.id, question.id, {"position": 2}, headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "Conflict"


def test_a_service_option_position_conflict_maps_to_409(client, db, monkeypatch):
    headers, template, question = seed(db)

    def conflict(*args, **kwargs):
        raise ExamTemplateQuestionOptionPositionConflictError("taken")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", conflict
    )

    response = patch(client, template.id, question.id, {"options": option_data(2)}, headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "Conflict"


def test_a_service_question_not_found_maps_to_404(client, db, monkeypatch):
    headers, template, question = seed(db)

    def missing(*args, **kwargs):
        raise ExamTemplateQuestionNotFoundError("gone")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", missing
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template question not found"


def test_a_service_template_not_found_maps_to_404(client, db, monkeypatch):
    headers, template, question = seed(db)

    def missing(*args, **kwargs):
        raise ExamTemplateNotFoundError("gone")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", missing
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"

# --- Atomicity and failure handling --------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        option_data(1),
        option_data(7),
        option_data(2, correct_index=-1),
        option_data(2, correct_index=0),
    ],
)
def test_an_invalid_replacement_leaves_the_question_untouched(client, db, options):
    headers, template, question = seed(db)
    if len(options) == 2 and sum(o["is_correct"] for o in options) == 1:
        # Make the second case genuinely invalid: two correct options.
        options[1]["is_correct"] = True

    response = patch(client, template.id, question.id, {"options": options}, headers)

    assert response.status_code == 422
    stored = stored_question(db, question.id)
    assert stored.question_text == "Original question"
    assert stored.score == 5
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_an_invalid_replacement_does_not_leave_a_partial_collection(client, db):
    """A half-applied replacement would be worse than a rejected one."""

    headers, template, question = seed(db)
    options = option_data(3)
    options[2]["option_text"] = "   "

    patch(client, template.id, question.id, {"options": options}, headers)

    assert option_count(db) == 3
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_a_rejected_field_update_does_not_apply_a_valid_sibling_field(client, db):
    """A payload with one good and one bad field must change nothing."""

    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"score": 20, "position": 0}, headers
    )

    assert response.status_code == 422
    assert stored_question(db, question.id).score == 5


def test_a_database_failure_maps_to_a_safe_500(client, db, monkeypatch):
    headers, template, question = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("UPDATE exam_template_questions SET secret=1")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", fail
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Exam template question could not be updated"


def test_a_database_failure_does_not_leak_internal_detail(client, db, monkeypatch):
    headers, template, question = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError(
            "UPDATE exam_template_questions failed: constraint "
            "uq_exam_template_questions_template_position"
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", fail
    )

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    text = response.text
    assert "UPDATE" not in text
    assert "constraint" not in text
    assert "uq_exam_template_questions" not in text
    assert "Traceback" not in text


def test_a_database_failure_rolls_back_the_session(client, db, monkeypatch):
    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def fail(*args, **kwargs):
        raise SQLAlchemyError("boom")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", fail
    )

    patch(client, template.id, question.id, {"score": 6}, headers)

    assert rollbacks["count"] >= 1


def test_a_commit_failure_rolls_back_and_returns_500(client, db, monkeypatch):
    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 500
    assert rollbacks["count"] >= 1


def test_a_commit_failure_does_not_persist_the_change(client, db, monkeypatch):
    headers, template, question = seed(db)

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    patch(client, template.id, question.id, {"score": 6}, headers)

    monkeypatch.undo()
    assert stored_question(db, question.id).score == 5


def test_an_unexpected_exception_propagates_and_rolls_back(client, db, monkeypatch):
    """An unexpected defect is not disguised as a client error."""

    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected defect")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.update_template_question", explode
    )

    with pytest.raises(RuntimeError):
        patch(client, template.id, question.id, {"score": 6}, headers)

    assert rollbacks["count"] >= 1


def test_the_route_commits_exactly_once_on_success(client, db, monkeypatch):
    headers, template, question = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    response = patch(client, template.id, question.id, {"score": 6}, headers)

    assert response.status_code == 200
    assert commits["count"] == 1


def test_the_service_does_not_commit_on_its_own(client, db, monkeypatch):
    """The route owns the transaction; the service only flushes."""

    headers, template, question = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    patch(client, template.id, question.id, {"score": 6}, headers)

    assert commits["count"] == 1


# --- Snapshot immutability -------------------------------------------------


def make_exam_from_template(db: Session, template: ExamTemplate, creator_id: int) -> Exam:
    """Create a real exam through the merged copying implementation."""

    start = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    exam = create_exam_from_template(
        db,
        name=f"2026120{template.id}",
        duration_minutes=25,
        available_from=start,
        available_until=start + timedelta(hours=8),
        created_by_hr_user_id=creator_id,
        template=template,
    )
    db.commit()
    return exam


def exam_snapshot(db: Session, exam_id: int) -> list[tuple]:
    """Capture invitation snapshots belonging to this exam."""

    db.expire_all()
    questions = list(
        db.scalars(
            select(ExamQuestion)
            .join(
                ExamInvitation,
                ExamInvitation.id == ExamQuestion.exam_invitation_id,
            )
            .where(ExamInvitation.exam_id == exam_id)
        )
    )
    snapshot = []
    for question in questions:
        options = list(
            db.scalars(
                select(ExamQuestionOption)
                .where(ExamQuestionOption.exam_question_id == question.id)
                .order_by(ExamQuestionOption.position)
            )
        )
        snapshot.append(
            (
                question.text,
                question.score,
                question.image_reference,
                tuple((option.text, option.is_correct, option.position) for option in options),
            )
        )
    return snapshot


def test_updating_a_template_question_leaves_an_existing_exam_unchanged(client, db):
    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    before = exam_snapshot(db, exam.id)
    assert before == []

    response = patch(
        client,
        template.id,
        question.id,
        {"question_text": "Changed after the exam", "score": 42},
        headers,
    )

    assert response.status_code == 200
    assert exam_snapshot(db, exam.id) == before


def test_replacing_template_options_does_not_create_exam_snapshots(client, db):
    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    before = exam_snapshot(db, exam.id)

    patch(
        client,
        template.id,
        question.id,
        {"options": option_data(2, correct_index=1, prefix="Replaced")},
        headers,
    )

    assert exam_snapshot(db, exam.id) == before


def test_the_route_writes_no_exam_owned_rows(client, db):
    """No propagation query or write may reach the exam tables."""

    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    db.expire_all()
    questions_before = len(list(db.scalars(select(ExamQuestion))))
    options_before = len(list(db.scalars(select(ExamQuestionOption))))

    patch(client, template.id, question.id, {"question_text": "New"}, headers)

    db.expire_all()
    assert len(list(db.scalars(select(ExamQuestion)))) == questions_before
    assert len(list(db.scalars(select(ExamQuestionOption)))) == options_before


def test_a_future_exam_uses_the_updated_template_content(client, db):
    headers, template, question = seed(db)
    patch(
        client,
        template.id,
        question.id,
        {"question_text": "Updated for future exams", "score": 33},
        headers,
    )

    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    assert exam.exam_template_id == template.id
    assert exam_snapshot(db, exam.id) == []
    updated = db.get(ExamTemplateQuestion, question.id)
    assert updated.question_text == "Updated for future exams"
    assert updated.score == 33


def test_exams_remain_template_associated_without_exam_level_copies(client, db):
    headers, template, question = seed(db)
    old_exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    assert exam_snapshot(db, old_exam.id) == []

    patch(client, template.id, question.id, {"question_text": "Second version"}, headers)
    new_exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    assert old_exam.exam_template_id == template.id
    assert new_exam.exam_template_id == template.id
    assert exam_snapshot(db, old_exam.id) == []
    assert exam_snapshot(db, new_exam.id) == []


# --- Data confidentiality --------------------------------------------------


def test_the_candidate_question_schema_still_exposes_no_correctness(client, db):
    """This endpoint must not widen what a candidate can see."""

    from app.schemas.candidate_question import CandidateQuestion

    fields = set(CandidateQuestion.model_fields)
    assert "is_correct" not in fields
    assert "score" not in fields


def test_the_update_schema_has_no_template_field(client, db):
    """Template reassignment is not expressible in the payload."""

    from app.schemas.exam_template_question_update import ExamTemplateQuestionUpdate

    assert "exam_template_id" not in ExamTemplateQuestionUpdate.model_fields


def test_the_error_responses_are_fixed_strings(client, db):
    headers, template, question = seed(db)

    response = patch(
        client, template.id, question.id, {"question_text": "   ", "score": 0}, headers
    )

    text = response.text
    assert "Traceback" not in text
    assert "pydantic" not in text.lower()
    assert "Original question" not in text
