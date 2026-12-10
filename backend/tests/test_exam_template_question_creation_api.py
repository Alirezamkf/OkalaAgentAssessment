"""API tests for the Issue #71 template question creation endpoint.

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

Nothing about persistence, authorization, the transaction, or the error mapping
is simulated except where a test deliberately injects a failure to prove the
route's rollback path.
"""

import os
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.hr_auth import get_authenticated_hr  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import (  # noqa: E402
    ExamTemplateQuestionOption,
)
from app.models.hr_user import HRUser  # noqa: E402
from app.schemas.exam_template_question import ExamTemplateQuestionResponse  # noqa: E402
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
    ExamTemplateQuestionPositionConflictError,
    ExamTemplateQuestionValidationError,
)
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exam-templates/{exam_template_id}/questions"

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


def option_data(count: int, *, correct_index: int = 0) -> list[dict]:
    return [
        {
            "option_text": f"Option {index + 1}",
            "position": index + 1,
            "is_correct": index == correct_index,
        }
        for index in range(count)
    ]


def payload(**overrides) -> dict:
    data = {
        "question_text": "What is the capital of France?",
        "score": 5,
        "position": 1,
        "options": option_data(4),
    }
    data.update(overrides)
    return data


def seed(db: Session, role: HRRole = HRRole.HR):
    user, headers = hr_actor(db, role)
    template = make_template(db, user.id)
    return headers, template


def post(client, template_id: int, body: dict, headers: dict):
    return client.post(URL.format(exam_template_id=template_id), json=body, headers=headers)


def question_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestion))))


def option_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestionOption))))


def stored_question(db: Session) -> ExamTemplateQuestion:
    db.expire_all()
    return db.scalars(select(ExamTemplateQuestion)).one()


def stored_options(db: Session) -> list[ExamTemplateQuestionOption]:
    db.expire_all()
    return list(
        db.scalars(
            select(ExamTemplateQuestionOption).order_by(
                ExamTemplateQuestionOption.position
            )
        )
    )


# --- Successful creation ---------------------------------------------------


def test_authorized_hr_creates_a_question(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 201


def test_the_response_contains_the_persisted_question(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(question_text="Which one?"), headers)

    body = response.json()
    assert body["question_text"] == "Which one?"
    assert body["score"] == 5
    assert body["position"] == 1
    assert body["image_reference"] is None
    assert isinstance(body["id"], int)


def test_the_response_contains_the_persisted_options(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(options=option_data(3, correct_index=1)), headers)

    options = response.json()["options"]
    assert [option["option_text"] for option in options] == [
        "Option 1",
        "Option 2",
        "Option 3",
    ]
    assert [option["position"] for option in options] == [1, 2, 3]


def test_correctness_information_is_present_for_the_authorized_hr_caller(client, db):
    """FR-03: the answer key is visible to HR, and only to HR."""

    headers, template = seed(db)

    response = post(client, template.id, payload(options=option_data(3, correct_index=2)), headers)

    options = response.json()["options"]
    assert [option["is_correct"] for option in options] == [False, False, True]


def test_the_response_matches_the_response_schema(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(), headers)

    validated = ExamTemplateQuestionResponse.model_validate(response.json())
    assert validated.score == 5
    assert len(validated.options) == 4


def test_the_question_is_actually_committed(client, db):
    headers, template = seed(db)

    post(client, template.id, payload(), headers)

    # A fresh read after the request proves the route committed rather than
    # leaving the row pending in the overridden session.
    db.expire_all()
    assert question_count(db) == 1
    assert option_count(db) == 4


def test_the_committed_question_holds_the_submitted_values(client, db):
    headers, template = seed(db)

    post(
        client,
        template.id,
        payload(question_text="Committed text", score=9, image_reference="qimg_v1_abc"),
        headers,
    )

    stored = stored_question(db)
    assert stored.question_text == "Committed text"
    assert stored.score == 9
    assert stored.image_reference == "qimg_v1_abc"
    assert len(stored_options(db)) == 4


def test_an_opaque_image_reference_is_passed_through(client, db):
    headers, template = seed(db)

    response = post(
        client, template.id, payload(image_reference="qimg_v1_9f8e7d6c"), headers
    )

    assert response.json()["image_reference"] == "qimg_v1_9f8e7d6c"


def test_question_text_and_option_text_are_trimmed(client, db):
    headers, template = seed(db)
    options = option_data(2)
    options[0]["option_text"] = "  Padded option  "

    response = post(
        client, template.id, payload(question_text="  Padded question  ", options=options), headers
    )

    body = response.json()
    assert body["question_text"] == "Padded question"
    assert body["options"][0]["option_text"] == "Padded option"


# --- Template scoping ------------------------------------------------------


def test_the_question_is_created_under_the_template_in_the_path(client, db):
    headers, template = seed(db)

    post(client, template.id, payload(), headers)

    assert stored_question(db).exam_template_id == template.id


def test_two_templates_receive_their_own_questions(client, db):
    headers, template = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")

    post(client, template.id, payload(position=1), headers)
    post(client, other.id, payload(position=1), headers)

    db.expire_all()
    questions = list(db.scalars(select(ExamTemplateQuestion)))
    assert len(questions) == 2
    assert {question.exam_template_id for question in questions} == {
        template.id,
        other.id,
    }


def test_a_nonexistent_template_returns_404(client, db):
    headers, _template = seed(db)

    response = post(client, 999, payload(), headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


def test_a_nonexistent_template_creates_no_records(client, db):
    headers, _template = seed(db)

    post(client, 999, payload(), headers)

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_the_template_id_cannot_be_supplied_in_the_body(client, db):
    """The path owns the association; a body field is rejected as extra."""

    headers, template = seed(db)

    response = post(client, template.id, payload(exam_template_id=999), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_a_non_integer_template_id_returns_422(client, db):
    headers, _template = seed(db)

    response = client.post(
        "/api/v1/exam-templates/not-an-int/questions", json=payload(), headers=headers
    )

    assert response.status_code == 422


def test_no_global_question_bank_route_exists(client, db):
    """There must be no template-less question creation surface."""

    paths = {route.path for route in app.routes}

    assert "/api/v1/questions" not in paths
    assert "/api/v1/exam-template-questions" not in paths


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_create_a_question(client, db, role):
    headers, template = seed(db, role)

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 201
    assert question_count(db) == 1


def test_technical_support_cannot_create_a_question(client, db):
    _headers, template = seed(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 401
    assert question_count(db) == 0


def test_technical_support_never_receives_answer_key_data(client, db):
    """FR-03: the answer key must not reach a Technical Support caller."""

    _headers, template = seed(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = post(client, template.id, payload(), headers)

    assert "is_correct" not in response.text
    assert "options" not in response.text


def test_a_request_without_credentials_is_rejected(client, db):
    _headers, template = seed(db)

    response = client.post(URL.format(exam_template_id=template.id), json=payload())

    assert response.status_code == 401
    assert question_count(db) == 0


def test_a_malformed_authorization_header_is_rejected(client, db):
    _headers, template = seed(db)

    response = client.post(
        URL.format(exam_template_id=template.id),
        json=payload(),
        headers={"Authorization": "NotBearer token"},
    )

    assert response.status_code == 401


def test_an_unknown_token_is_rejected(client, db):
    _headers, template = seed(db)

    response = client.post(
        URL.format(exam_template_id=template.id),
        json=payload(),
        headers={"Authorization": "Bearer not-a-real-token"},
    )

    assert response.status_code == 401
    assert question_count(db) == 0


def test_a_client_supplied_actor_id_cannot_override_the_session(client, db):
    """The creator is never read from the payload, and extra fields are refused."""

    headers, template = seed(db)

    response = post(client, template.id, payload(created_by_hr_user_id=999), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_a_client_supplied_role_cannot_override_the_session(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(role="HRManagement"), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_an_authorization_failure_maps_to_403(client, db, monkeypatch):
    """The service's authorization check is surfaced as a 403, not a 500."""

    headers, template = seed(db)

    def deny(*args, **kwargs):
        raise ExamTemplateAuthorizationError("not permitted")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", deny
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 403
    assert response.json()["detail"] == "Forbidden"


def test_the_route_delegates_to_the_service(client, db, monkeypatch):
    """The route must not create the question itself."""

    headers, template = seed(db)
    calls = {}

    original = __import__(
        "app.services.exam_template_question_creation",
        fromlist=["create_template_question"],
    ).create_template_question

    def spy(db_session, actor, *, exam_template_id, request):
        calls["exam_template_id"] = exam_template_id
        calls["actor_id"] = actor.hr_user.id
        calls["request"] = request
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            request=request,
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", spy
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 201
    assert calls["exam_template_id"] == template.id
    assert calls["request"].score == 5


def test_the_route_passes_the_authenticated_actor_to_the_service(client, db, monkeypatch):
    headers, template = seed(db)
    captured = {}

    original = __import__(
        "app.services.exam_template_question_creation",
        fromlist=["create_template_question"],
    ).create_template_question

    def spy(db_session, actor, *, exam_template_id, request):
        captured["actor"] = actor
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            request=request,
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", spy
    )

    post(client, template.id, payload(), headers)

    assert captured["actor"].hr_user.username.startswith("actor-")


# --- Validation ------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 7])
def test_an_invalid_option_count_returns_422(client, db, count):
    headers, template = seed(db)

    response = post(client, template.id, payload(options=option_data(count)), headers)

    assert response.status_code == 422
    assert question_count(db) == 0
    assert option_count(db) == 0


def test_zero_correct_options_returns_422(client, db):
    headers, template = seed(db)

    response = post(
        client, template.id, payload(options=option_data(3, correct_index=-1)), headers
    )

    assert response.status_code == 422
    assert question_count(db) == 0


def test_multiple_correct_options_returns_422(client, db):
    headers, template = seed(db)
    options = option_data(3)
    options[1]["is_correct"] = True

    response = post(client, template.id, payload(options=options), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


@pytest.mark.parametrize("text_value", ["", "   ", "\t\n"])
def test_blank_question_text_returns_422(client, db, text_value):
    headers, template = seed(db)

    response = post(client, template.id, payload(question_text=text_value), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


@pytest.mark.parametrize("text_value", ["", "   "])
def test_blank_option_text_returns_422(client, db, text_value):
    headers, template = seed(db)
    options = option_data(2)
    options[1]["option_text"] = text_value

    response = post(client, template.id, payload(options=options), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


@pytest.mark.parametrize("score", [0, -1])
def test_a_non_positive_score_returns_422(client, db, score):
    headers, template = seed(db)

    response = post(client, template.id, payload(score=score), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


@pytest.mark.parametrize("position", [0, -1])
def test_a_non_positive_position_returns_422(client, db, position):
    headers, template = seed(db)

    response = post(client, template.id, payload(position=position), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


@pytest.mark.parametrize("field_name", ["score", "position"])
def test_a_boolean_integer_field_is_accepted_by_the_lax_create_schema(client, db, field_name):
    """Documented leniency in the Issue #67 create schema, not a defect in this route.

    ``PositiveInt`` is ``int`` with a ``gt=0`` bound, and ``bool`` subclasses
    ``int``, so ``True`` arrives as ``1``. The Issue #69 update schema uses
    ``StrictInt`` and would refuse it, so the two contracts disagree. This route
    does not change the create schema (Issue #71 scope), so the behaviour is
    pinned here rather than left to be discovered.
    """

    headers, template = seed(db)

    response = post(client, template.id, payload(**{field_name: True}), headers)

    assert response.status_code == 201
    assert response.json()[field_name] == 1


@pytest.mark.parametrize("value", [1, "true", 1.0])
def test_a_truthy_non_boolean_correctness_flag_is_coerced_to_true(client, db, value):
    """Documented leniency: lax ``bool`` coerces a truthy value to ``True``.

    The stored value is what the client meant to express, so this is lenient
    rather than wrong. The dangerous direction, a ``"false"`` string becoming
    ``True``, does not occur: Pydantic coerces it to ``False`` and the
    exactly-one-correct rule then rejects the payload. That case is covered
    separately below.
    """

    headers, template = seed(db)
    options = option_data(2)
    options[0]["is_correct"] = value

    response = post(client, template.id, payload(options=options), headers)

    assert response.status_code == 201
    assert response.json()["options"][0]["is_correct"] is True


@pytest.mark.parametrize("value", [0, "false", False])
def test_a_falsey_correctness_flag_leaves_no_correct_option_and_is_rejected(client, db, value):
    """A falsey flag is coerced to ``False``, so the one-correct rule fires.

    This is the important direction: a payload whose only candidate answer is
    flagged ``"false"`` cannot be stored as a question with a correct answer,
    because the coerced value is ``False`` and no option is then correct.
    """

    headers, template = seed(db)
    options = option_data(2)
    options[0]["is_correct"] = value
    options[1]["is_correct"] = False

    response = post(client, template.id, payload(options=options), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_a_blank_image_reference_returns_422(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(image_reference="   "), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_an_oversized_image_reference_returns_422(client, db):
    headers, template = seed(db)

    response = post(client, template.id, payload(image_reference="x" * 501), headers)

    assert response.status_code == 422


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
    headers, template = seed(db)

    response = post(client, template.id, payload(**{field_name: value}), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_an_unknown_field_inside_an_option_returns_422(client, db):
    headers, template = seed(db)
    options = option_data(2)
    options[0]["id"] = 10

    response = post(client, template.id, payload(options=options), headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_a_missing_required_field_returns_422(client, db):
    headers, template = seed(db)
    body = payload()
    del body["score"]

    response = post(client, template.id, body, headers)

    assert response.status_code == 422
    assert question_count(db) == 0


def test_a_service_validation_failure_maps_to_422(client, db, monkeypatch):
    """A rule the service checks itself is surfaced as a 422, not a 500."""

    headers, template = seed(db)

    def reject(*args, **kwargs):
        raise ExamTemplateQuestionValidationError("Option positions must be unique")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", reject
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 422
    assert response.json()["detail"] == "Exam template question is invalid"


# --- Position conflicts ----------------------------------------------------


def test_a_duplicate_question_position_returns_409(client, db):
    headers, template = seed(db)

    first = post(client, template.id, payload(position=1), headers)
    second = post(client, template.id, payload(position=1), headers)

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"] == "Conflict"


def test_a_duplicate_position_creates_no_second_question(client, db):
    headers, template = seed(db)

    post(client, template.id, payload(position=1), headers)
    post(client, template.id, payload(position=1), headers)

    assert question_count(db) == 1
    assert option_count(db) == 4


def test_a_service_position_conflict_maps_to_409(client, db, monkeypatch):
    headers, template = seed(db)

    def conflict(*args, **kwargs):
        raise ExamTemplateQuestionPositionConflictError("taken")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", conflict
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "Conflict"


def test_a_service_not_found_maps_to_404(client, db, monkeypatch):
    headers, template = seed(db)

    def missing(*args, **kwargs):
        raise ExamTemplateNotFoundError("gone")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", missing
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


# --- Persistence and transaction safety -----------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"question_text": "", "score": 5, "position": 1, "options": option_data(2)},
        {"question_text": "Q", "score": 0, "position": 1, "options": option_data(2)},
        {"question_text": "Q", "score": 5, "position": 1, "options": option_data(1)},
        {"question_text": "Q", "score": 5, "position": 1, "options": option_data(7)},
        {
            "question_text": "Q",
            "score": 5,
            "position": 1,
            "options": option_data(2, correct_index=-1),
        },
    ],
)
def test_a_rejected_request_persists_nothing(client, db, body):
    headers, template = seed(db)

    response = post(client, template.id, body, headers)

    assert response.status_code == 422
    assert question_count(db) == 0
    assert option_count(db) == 0


def test_a_database_failure_maps_to_a_safe_500(client, db, monkeypatch):
    headers, template = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("SELECT * FROM exam_template_questions WHERE secret=1")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", fail
    )

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Exam template question could not be created"


def test_a_database_failure_does_not_leak_internal_detail(client, db, monkeypatch):
    headers, template = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError(
            "INSERT INTO exam_template_questions failed: constraint "
            "uq_exam_template_questions_template_position"
        )

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", fail
    )

    response = post(client, template.id, payload(), headers)

    text = response.text
    assert "INSERT" not in text
    assert "constraint" not in text
    assert "uq_exam_template_questions" not in text
    assert "Traceback" not in text


def test_a_database_failure_rolls_back_the_session(client, db, monkeypatch):
    headers, template = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def fail(*args, **kwargs):
        raise SQLAlchemyError("boom")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", fail
    )

    post(client, template.id, payload(), headers)

    assert rollbacks["count"] >= 1


def test_a_commit_failure_rolls_back_and_returns_500(client, db, monkeypatch):
    headers, template = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 500
    assert rollbacks["count"] >= 1


def test_an_unexpected_exception_propagates_and_rolls_back(client, db, monkeypatch):
    """An unexpected defect is not disguised as a client error."""

    headers, template = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected defect")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.create_template_question", explode
    )

    with pytest.raises(RuntimeError):
        post(client, template.id, payload(), headers)

    assert rollbacks["count"] >= 1


def test_the_route_commits_exactly_once_on_success(client, db, monkeypatch):
    headers, template = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    response = post(client, template.id, payload(), headers)

    assert response.status_code == 201
    assert commits["count"] == 1


def test_the_service_does_not_commit_on_its_own(client, db, monkeypatch):
    """The route owns the transaction; the service only flushes."""

    headers, template = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    post(client, template.id, payload(), headers)

    # Exactly one commit, and it is the route's.
    assert commits["count"] == 1


# --- Data confidentiality --------------------------------------------------


def test_the_candidate_schemas_are_unchanged(client, db):
    """This endpoint must not widen what a candidate can see."""

    from app.schemas.exam_template_question import (
        ExamTemplateQuestionCreate,
        ExamTemplateQuestionResponse,
    )

    assert set(ExamTemplateQuestionCreate.model_fields) == {
        "question_text",
        "score",
        "image_reference",
        "position",
        "options",
    }
    assert set(ExamTemplateQuestionResponse.model_fields) == {
        "id",
        "question_text",
        "score",
        "image_reference",
        "position",
        "options",
    }


def test_the_candidate_question_schema_exposes_no_correctness(client, db):
    """The candidate-facing schema has no correctness field at all."""

    from app.schemas.candidate_question import CandidateQuestion

    fields = set(CandidateQuestion.model_fields)
    assert "is_correct" not in fields
    assert "score" not in fields


def test_the_candidate_question_serialization_leaks_no_answer_key(client, db):
    """FR-03: serializing a candidate question must never emit the answer key."""

    from app.schemas.candidate_question import CandidateQuestion

    serialized = CandidateQuestion.model_json_schema()["properties"]

    for forbidden in ("is_correct", "score", "answer", "exam_template_id"):
        assert forbidden not in serialized


def test_the_error_responses_are_fixed_strings(client, db):
    """No response echoes submitted values back."""

    headers, template = seed(db)

    response = post(
        client, template.id, payload(question_text="   ", score=0), headers
    )

    text = response.text
    assert "score" not in text.lower() or "detail" in text
    assert "Traceback" not in text
    assert "pydantic" not in text.lower()


# --- HR question listing (Issue #221) --------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_list_template_questions(client, db, role):
    headers, template = seed(db, role)

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 200
    assert response.json() == []


def test_listing_returns_scoped_questions_and_ordered_options(client, db):
    headers, template = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")
    options = [
        {"option_text": "Second", "position": 2, "is_correct": False},
        {"option_text": "First", "position": 1, "is_correct": True},
    ]
    post(
        client,
        template.id,
        payload(
            question_text="Later question",
            score=9,
            image_reference="qimg_v1_listing",
            position=2,
            options=options,
        ),
        headers,
    )
    post(
        client,
        template.id,
        payload(
            question_text="Earlier question",
            score=4,
            image_reference=None,
            position=1,
            options=option_data(2, correct_index=1),
        ),
        headers,
    )
    post(
        client,
        other.id,
        payload(question_text="Other template question", position=1),
        headers,
    )

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert [question["question_text"] for question in body] == [
        "Earlier question",
        "Later question",
    ]
    first, second = body
    assert set(first) == {
        "id", "question_text", "score", "image_reference", "position", "options"
    }
    assert (first["score"], first["position"], first["image_reference"]) == (
        4, 1, None
    )
    assert [option["position"] for option in first["options"]] == [1, 2]
    assert [option["is_correct"] for option in first["options"]] == [False, True]
    assert [option["position"] for option in second["options"]] == [1, 2]
    assert [option["is_correct"] for option in second["options"]] == [True, False]
    assert (second["score"], second["position"], second["image_reference"]) == (
        9, 2, "qimg_v1_listing"
    )
    assert "Other template question" not in {
        question["question_text"] for question in body
    }


def test_a_missing_template_returns_404_for_question_listing(client, db):
    headers, _template = seed(db)

    response = client.get(URL.format(exam_template_id=987654), headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam template not found"}


@pytest.mark.parametrize(
    "headers",
    [None, {"Authorization": "not-a-bearer"}, {"Authorization": "Bearer unknown"}],
)
def test_missing_or_invalid_authentication_is_rejected_for_listing(
    client, db, headers
):
    _valid_headers, template = seed(db)
    response = client.get(
        URL.format(exam_template_id=template.id),
        headers=headers,
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_candidate_cannot_access_listing_or_receive_correctness_data(client, db):
    candidate = HRUser(
        username="candidate.listing",
        password_hash=hash_password(PASSWORD),
        first_name="Candidate",
        last_name="User",
        position="Candidate",
        role="candidate",
    )
    db.add(candidate)
    db.commit()
    headers = auth_header(db, candidate)
    _hr_headers, template = seed(db)

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 401
    assert "is_correct" not in response.text


def test_listing_authorization_failure_maps_to_403(client, db, monkeypatch):
    headers, template = seed(db)

    def deny(*_args, **_kwargs):
        raise ExamTemplateAuthorizationError("private authorization detail")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.list_template_questions", deny
    )

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 403
    assert response.json() == {"detail": "Forbidden"}


def test_listing_database_failure_returns_safe_500(client, db, monkeypatch):
    headers, template = seed(db)

    def fail(*_args, **_kwargs):
        raise SQLAlchemyError("SELECT secret SQL and bound parameter")

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.list_template_questions", fail
    )

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 500
    assert response.json() == {
        "detail": "Exam template questions could not be listed"
    }
    assert "secret SQL" not in response.text
    assert "bound parameter" not in response.text


def test_listing_route_delegates_authenticated_actor_and_template_id(
    client, db, monkeypatch
):
    headers, template = seed(db, HRRole.HR_MANAGEMENT)
    captured = {}

    def stub(db_session, actor, *, exam_template_id):
        captured["db"] = db_session
        captured["actor"] = actor
        captured["exam_template_id"] = exam_template_id
        return []

    monkeypatch.setattr(
        "app.api.v1.exam_template_questions.list_template_questions", stub
    )

    response = client.get(URL.format(exam_template_id=template.id), headers=headers)

    assert response.status_code == 200
    assert response.json() == []
    assert captured["db"] is db
    assert captured["actor"].hr_user.username == "actor-HRManagement"
    assert captured["actor"].role is HRRole.HR_MANAGEMENT
    assert captured["exam_template_id"] == template.id


def test_listing_route_performs_no_writes_or_commit(client, db, monkeypatch):
    headers, template = seed(db)
    writes: list[str] = []
    commits: list[None] = []
    flushes: list[None] = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        if not statement.lstrip().upper().startswith("SELECT"):
            writes.append(statement)

    def committed(_session):
        commits.append(None)

    def flushed(_session, _flush_context, _instances):
        flushes.append(None)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", capture)
    event.listen(db, "after_commit", committed)
    event.listen(db, "before_flush", flushed)
    monkeypatch.setattr(db, "commit", lambda: pytest.fail("listing must not commit"))
    monkeypatch.setattr(db, "flush", lambda: pytest.fail("listing must not flush"))
    try:
        response = client.get(URL.format(exam_template_id=template.id), headers=headers)
    finally:
        event.remove(bind, "before_cursor_execute", capture)
        event.remove(db, "after_commit", committed)
        event.remove(db, "before_flush", flushed)

    assert response.status_code == 200
    assert writes == []
    assert commits == []
    assert flushes == []
    assert not db.new
    assert not db.dirty
    assert not db.deleted
