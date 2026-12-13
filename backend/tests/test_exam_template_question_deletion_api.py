"""API tests for the Issue #74 template question deletion endpoint.

These tests drive the real FastAPI application through ``TestClient`` over an
in-memory SQLite database, following the established API test pattern from
Issues #71 and #72: the schema is created from explicit DDL that mirrors the ORM
constraints, foreign keys are enforced, the ``get_db`` dependency is overridden
with a real session, and authentication goes through the real ``issue_session``
helper so the bearer tokens are the ones the dependency actually validates.

What the governing rules are
----------------------------
FR-02 (page 6) governs question content and is untouched here: deletion removes
a question, it does not re-validate one. FR-03 (page 6) keeps the answer key with
HR, which is why this route is HR-only and why a successful deletion returns no
body at all rather than echoing the deleted content back.

FR-01 (page 6, section 7.1) locks the questions, the answer key, the duration,
and the availability window of an *actual exam* once its first attempt enters
``In Progress``. A reusable template has no attempts, so that lock is
deliberately not applied to template content. The tests below prove that
directly: a template whose exam already has an ``In Progress`` attempt still
allows its question to be deleted, and no query ever touches the attempt table.

The Issue #74 text asks for a 409 when "the associated exam is locked". That
conflicts with the PRD, which establishes no lock on reusable template content,
so the PRD wins and no lock-related 409 exists. The tests assert its absence
rather than its presence.

Nothing about persistence, authorization, the transaction, or the error mapping
is simulated except where a test deliberately injects a failure to prove the
route's rollback path.
"""

import ast
import inspect
import os
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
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
from app.services.exam_name import create_exam_from_template  # noqa: E402
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
)
from app.services.exam_template_question_update import (  # noqa: E402
    ExamTemplateQuestionNotFoundError,
)
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exam-templates/{exam_template_id}/questions/{question_id}"
ROUTE_MODULE = "app.api.v1.exam_template_questions"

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
    # Only the columns this suite needs, so a real ``In Progress`` attempt can be
    # seeded and proven irrelevant to a template deletion.
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, "
    "exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL, "
    "deadline_at DATETIME NOT NULL)",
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
    # in production, so the route's commit does not expire the instance a later
    # assertion reads and a read does not flush behind the service's back.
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


def delete(client, template_id: int, question_id: int, headers: dict):
    return client.delete(
        URL.format(exam_template_id=template_id, question_id=question_id),
        headers=headers,
    )


def stored_question(db: Session, question_id: int) -> ExamTemplateQuestion | None:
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


def question_ids(db: Session) -> list[int]:
    db.expire_all()
    return sorted(question.id for question in db.scalars(select(ExamTemplateQuestion)))


def option_ids(db: Session) -> list[int]:
    db.expire_all()
    return sorted(option.id for option in db.scalars(select(ExamTemplateQuestionOption)))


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


def add_in_progress_attempt(db: Session, exam_id: int) -> None:
    """Seed a real attempt already past the FR-01 lock point."""

    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(exam_id, candidate_id, exam_invitation_id, status, deadline_at) "
            "VALUES (:exam_id, :candidate_id, :invitation_id, :status, :deadline_at)"
        ),
        {
            "exam_id": exam_id,
            "candidate_id": 1,
            "invitation_id": 1,
            "status": "In Progress",
            "deadline_at": "2026-12-01 17:00:00",
        },
    )
    db.commit()


def attempt_rows(db: Session) -> list[tuple]:
    db.expire_all()
    result = db.execute(
        text("SELECT exam_id, status FROM assessment_attempts ORDER BY id")
    )
    return [tuple(row) for row in result]


def route_code() -> str:
    """Return the route module's code with every docstring removed.

    Prose is not behaviour. The module documents at length that no exam lock is
    applied, so a plain substring search would match the explanation instead of
    an actual rule. Stripping docstrings leaves only executable code, which is
    what these structural assertions are about.
    """

    from app.api.v1 import exam_template_questions as route_module

    tree = ast.parse(inspect.getsource(route_module))
    for node in ast.walk(tree):
        if isinstance(
            node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


# --- Successful deletion ---------------------------------------------------


def test_a_successful_deletion_returns_204(client, db):
    headers, template, question = seed(db)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204


def test_a_successful_deletion_returns_no_body(client, db):
    """204 means no content: the deleted question is not echoed back."""

    headers, template, question = seed(db)

    response = delete(client, template.id, question.id, headers)

    assert response.content == b""
    assert "Original question" not in response.text
    assert "is_correct" not in response.text


def test_a_successful_deletion_removes_the_question(client, db):
    headers, template, question = seed(db)

    delete(client, template.id, question.id, headers)

    assert stored_question(db, question.id) is None


def test_a_successful_deletion_removes_the_options(client, db):
    headers, template, question = seed(db)
    assert len(stored_options(db, question.id)) == 3

    delete(client, template.id, question.id, headers)

    assert stored_options(db, question.id) == []


def test_a_successful_deletion_leaves_no_orphaned_option_rows(client, db):
    headers, template, question = seed(db)

    delete(client, template.id, question.id, headers)

    assert option_ids(db) == []


def test_a_successful_deletion_leaves_other_questions_intact(client, db):
    headers, template, question = seed(db)
    other = make_question(db, template, question_text="Second question", position=2)

    delete(client, template.id, question.id, headers)

    assert question_ids(db) == [other.id]
    assert len(stored_options(db, other.id)) == 3


def test_a_successful_deletion_does_not_delete_the_template(client, db):
    headers, template, question = seed(db)

    delete(client, template.id, question.id, headers)

    db.expire_all()
    assert db.get(ExamTemplate, template.id) is not None


def test_the_deletion_is_committed(client, db):
    """The route owns the commit, so the row is gone for a later reader."""

    headers, template, question = seed(db)

    delete(client, template.id, question.id, headers)

    db.expire_all()
    assert (
        db.scalars(
            select(ExamTemplateQuestion).where(ExamTemplateQuestion.id == question.id)
        ).first()
        is None
    )


def test_the_route_commits_exactly_once_on_success(client, db, monkeypatch):
    headers, template, question = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    monkeypatch.setattr(db, "commit", counting_commit)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert commits["count"] == 1


def test_the_service_does_not_commit_on_its_own(client, db):
    """The service only flushes; exactly one commit means the route made it."""

    headers, template, question = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    db.commit = counting_commit
    try:
        delete(client, template.id, question.id, headers)
    finally:
        db.commit = original_commit

    assert commits["count"] == 1


# --- Delegation ------------------------------------------------------------


def test_the_route_delegates_to_the_issue_73_service(client, db, monkeypatch):
    """The route must not delete the question itself."""

    headers, template, question = seed(db)
    calls = {"count": 0}

    original = __import__(
        "app.services.exam_template_question_deletion",
        fromlist=["delete_template_question"],
    ).delete_template_question

    def spy(db_session, actor, *, exam_template_id, question_id):
        calls["count"] += 1
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
        )

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", spy)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert calls["count"] == 1


def test_the_path_ids_are_passed_to_the_service_unchanged(client, db, monkeypatch):
    headers, template, question = seed(db)
    captured = {}

    original = __import__(
        "app.services.exam_template_question_deletion",
        fromlist=["delete_template_question"],
    ).delete_template_question

    def spy(db_session, actor, *, exam_template_id, question_id):
        captured["exam_template_id"] = exam_template_id
        captured["question_id"] = question_id
        captured["actor_id"] = actor.hr_user.id
        return original(
            db_session,
            actor,
            exam_template_id=exam_template_id,
            question_id=question_id,
        )

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", spy)

    delete(client, template.id, question.id, headers)

    assert captured["exam_template_id"] == template.id
    assert captured["question_id"] == question.id


def test_the_route_never_deletes_the_question_itself(client, db, monkeypatch):
    """A second deletion path in the route would be a second source of truth.

    The service is replaced with a no-op stub, so the only code that could
    remove the row is the route. ``db.delete`` must never be called.
    """

    headers, template, question = seed(db)
    deletions = {"count": 0}

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", lambda *a, **k: None)

    original_delete = db.delete

    def counting_delete(instance):
        deletions["count"] += 1
        return original_delete(instance)

    monkeypatch.setattr(db, "delete", counting_delete)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert deletions["count"] == 0


def test_the_route_declares_no_deletion_of_its_own():
    """No ORM delete or option cascade may be written in the route module."""

    source = route_code()
    assert "delete_template_question(" in source
    assert "db.delete(" not in source
    assert ".options = []" not in source
    # The route imports no ORM model, so it cannot reach a question or an option
    # row itself. (``ExamTemplateQuestionOptionPositionConflictError`` is an
    # exception type from the update service, not a model.)
    assert "app.models" not in source
    assert "ExamTemplateQuestionOption(" not in source


def test_the_deletion_logic_is_defined_once():
    """The route imports the Issue #73 service rather than re-implementing it."""

    from app.api.v1 import exam_template_questions as route_module

    assert route_module.delete_template_question.__module__ == (
        "app.services.exam_template_question_deletion"
    )


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_persisted_hr_role_can_delete_a_question(client, db, role):
    headers, template, question = seed(db, role)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert stored_question(db, question.id) is None


def test_technical_support_cannot_delete_a_question(client, db):
    _headers, template, question = seed(db)
    technical = make_technical(db, "tech")
    headers = technical_header(db, technical)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 401
    assert stored_question(db, question.id) is not None


def test_a_request_without_credentials_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = delete(client, template.id, question.id, {})

    assert response.status_code == 401
    assert stored_question(db, question.id) is not None


def test_a_malformed_authorization_header_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = delete(
        client, template.id, question.id, {"Authorization": "Token not-a-bearer"}
    )

    assert response.status_code == 401
    assert stored_question(db, question.id) is not None


def test_an_unknown_token_is_rejected(client, db):
    _headers, template, question = seed(db)

    response = delete(
        client, template.id, question.id, {"Authorization": "Bearer unknown-token"}
    )

    assert response.status_code == 401
    assert stored_question(db, question.id) is not None


def test_an_authorization_failure_maps_to_403(client, db, monkeypatch):
    headers, template, question = seed(db)

    def refuse(*args, **kwargs):
        raise ExamTemplateAuthorizationError("not permitted")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", refuse)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 403
    assert response.json()["detail"] == "Forbidden"
    assert stored_question(db, question.id) is not None


def test_a_client_supplied_actor_id_cannot_override_the_session(client, db):
    """No request field can name the actor; the path and session decide."""

    headers, template, question = seed(db)

    response = client.request(
        "DELETE",
        URL.format(exam_template_id=template.id, question_id=question.id),
        json={"actor_id": 999, "role": "HRAdmin"},
        headers=headers,
    )

    assert response.status_code == 204
    assert stored_question(db, question.id) is None


# --- Not found -------------------------------------------------------------


def test_a_nonexistent_template_returns_404(client, db):
    headers, _template, question = seed(db)

    response = delete(client, 9999, question.id, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"
    assert stored_question(db, question.id) is not None


def test_a_nonexistent_question_returns_404(client, db):
    headers, template, _question = seed(db)

    response = delete(client, template.id, 9999, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template question not found"


def test_a_question_in_another_template_cannot_be_deleted(client, db):
    headers, template, _question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")
    foreign = make_question(db, other, question_text="Belongs elsewhere")

    response = delete(client, template.id, foreign.id, headers)

    assert response.status_code == 404
    assert stored_question(db, foreign.id) is not None


def test_a_cross_template_attempt_reports_the_same_error_as_a_missing_question(
    client, db
):
    """Distinguishing the two would disclose another template's content."""

    headers, template, _question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")
    foreign = make_question(db, other, question_text="Belongs elsewhere")

    cross = delete(client, template.id, foreign.id, headers)
    missing = delete(client, template.id, 9999, headers)

    assert cross.status_code == missing.status_code == 404
    assert cross.json() == missing.json()


def test_a_cross_template_attempt_deletes_nothing(client, db):
    headers, template, question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")
    foreign = make_question(db, other, question_text="Belongs elsewhere")

    delete(client, template.id, foreign.id, headers)

    assert stored_question(db, foreign.id) is not None
    assert len(stored_options(db, foreign.id)) == 3
    assert stored_question(db, question.id) is not None


def test_a_service_template_not_found_maps_to_404(client, db, monkeypatch):
    headers, template, question = seed(db)

    def refuse(*args, **kwargs):
        raise ExamTemplateNotFoundError("missing")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", refuse)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template not found"


def test_a_service_question_not_found_maps_to_404(client, db, monkeypatch):
    headers, template, question = seed(db)

    def refuse(*args, **kwargs):
        raise ExamTemplateQuestionNotFoundError("missing")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", refuse)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam template question not found"


def test_a_not_found_response_does_not_echo_the_requested_ids(client, db):
    headers, template, _question = seed(db)

    response = delete(client, template.id, 424242, headers)

    assert "424242" not in response.text


# --- Database failures -----------------------------------------------------


def test_a_database_failure_maps_to_a_safe_500(client, db, monkeypatch):
    headers, template, question = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("DELETE FROM exam_template_questions WHERE id=1")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", fail)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Exam template question could not be deleted"


def test_a_database_failure_does_not_leak_internal_detail(client, db, monkeypatch):
    headers, template, question = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError(
            "DELETE FROM exam_template_question_options failed: constraint "
            "fk_exam_template_question_options_question"
        )

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", fail)

    response = delete(client, template.id, question.id, headers)

    text = response.text
    assert "DELETE" not in text
    assert "constraint" not in text
    assert "fk_exam_template_question_options" not in text
    assert "Traceback" not in text
    assert "sqlalchemy" not in text.lower()


def test_a_database_failure_rolls_back_the_session(client, db, monkeypatch):
    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    monkeypatch.setattr(db, "rollback", counting_rollback)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("boom")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", fail)

    delete(client, template.id, question.id, headers)

    assert rollbacks["count"] >= 1


def test_a_database_failure_leaves_the_question_in_place(client, db, monkeypatch):
    headers, template, question = seed(db)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("boom")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", fail)

    delete(client, template.id, question.id, headers)

    monkeypatch.undo()
    assert stored_question(db, question.id) is not None
    assert len(stored_options(db, question.id)) == 3


def test_a_commit_failure_rolls_back_and_returns_500(client, db, monkeypatch):
    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    monkeypatch.setattr(db, "rollback", counting_rollback)

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 500
    assert rollbacks["count"] >= 1


def test_a_commit_failure_does_not_persist_the_deletion(client, db, monkeypatch):
    headers, template, question = seed(db)

    def failing_commit():
        raise SQLAlchemyError("commit failed")

    monkeypatch.setattr(db, "commit", failing_commit)

    delete(client, template.id, question.id, headers)

    monkeypatch.undo()
    assert stored_question(db, question.id) is not None
    assert len(stored_options(db, question.id)) == 3


def test_an_unexpected_exception_propagates_and_rolls_back(client, db, monkeypatch):
    """An unexpected defect is not disguised as a client error."""

    headers, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    monkeypatch.setattr(db, "rollback", counting_rollback)

    def explode(*args, **kwargs):
        raise RuntimeError("unexpected defect")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", explode)

    with pytest.raises(RuntimeError):
        delete(client, template.id, question.id, headers)

    assert rollbacks["count"] >= 1


def test_an_unexpected_exception_is_not_translated_into_a_response(
    client, db, monkeypatch
):
    headers, template, question = seed(db)

    def explode(*args, **kwargs):
        raise ZeroDivisionError("unexpected defect")

    monkeypatch.setattr(f"{ROUTE_MODULE}.delete_template_question", explode)

    with pytest.raises(ZeroDivisionError):
        delete(client, template.id, question.id, headers)


def test_a_rejected_request_does_not_modify_persisted_records(client, db):
    """A 404 must leave every row exactly as it was."""

    headers, template, question = seed(db)
    other = make_template(db, template.created_by_hr_user_id, name="Other")
    foreign = make_question(db, other, question_text="Belongs elsewhere")
    before_questions = question_ids(db)
    before_options = option_ids(db)

    delete(client, template.id, foreign.id, headers)

    assert question_ids(db) == before_questions
    assert option_ids(db) == before_options
    assert stored_question(db, question.id) is not None


# --- Snapshot immutability -------------------------------------------------


def test_deleting_a_template_question_leaves_an_existing_exam_unchanged(client, db):
    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    before = exam_snapshot(db, exam.id)
    assert before == []

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert exam_snapshot(db, exam.id) == before


def test_the_existing_exam_still_exists_after_the_deletion(client, db):
    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    delete(client, template.id, question.id, headers)

    db.expire_all()
    assert db.get(Exam, exam.id) is not None


def test_the_exam_keeps_its_question_and_option_row_counts(client, db):
    headers, template, question = seed(db)
    make_exam_from_template(db, template, template.created_by_hr_user_id)

    db.expire_all()
    questions_before = len(list(db.scalars(select(ExamQuestion))))
    options_before = len(list(db.scalars(select(ExamQuestionOption))))
    assert questions_before == 0

    delete(client, template.id, question.id, headers)

    db.expire_all()
    assert len(list(db.scalars(select(ExamQuestion)))) == questions_before
    assert len(list(db.scalars(select(ExamQuestionOption)))) == options_before


def test_deleted_question_is_gone_from_template_without_exam_snapshots(client, db):
    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    delete(client, template.id, question.id, headers)

    assert stored_question(db, question.id) is None
    assert exam.exam_template_id == template.id
    assert exam_snapshot(db, exam.id) == []


def test_the_route_writes_no_exam_owned_rows(client, db):
    """No propagation query or write may reach the exam tables."""

    headers, template, question = seed(db)
    make_exam_from_template(db, template, template.created_by_hr_user_id)

    db.expire_all()
    questions_before = len(list(db.scalars(select(ExamQuestion))))
    options_before = len(list(db.scalars(select(ExamQuestionOption))))

    delete(client, template.id, question.id, headers)

    db.expire_all()
    assert len(list(db.scalars(select(ExamQuestion)))) == questions_before
    assert len(list(db.scalars(select(ExamQuestionOption)))) == options_before


def test_a_later_exam_keeps_the_template_without_question_snapshots(client, db):
    headers, template, question = seed(db)
    make_question(db, template, question_text="Survivor", position=2)

    delete(client, template.id, question.id, headers)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)

    assert exam.exam_template_id == template.id
    assert exam_snapshot(db, exam.id) == []
    assert db.scalars(
        select(ExamTemplateQuestion.question_text)
    ).all() == ["Survivor"]


# --- No invented exam lock -------------------------------------------------


def test_no_attempt_lock_is_applied_to_template_content(client, db):
    """FR-01 locks actual exam content, not reusable template content.

    The template's exam already has an ``In Progress`` attempt, which is exactly
    the state that locks the exam's own questions. The template question must
    still be deletable, because the PRD establishes no template-level lock.
    """

    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    add_in_progress_attempt(db, exam.id)
    assert attempt_rows(db) == [(exam.id, "In Progress")]

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert stored_question(db, question.id) is None


def test_a_locked_exam_does_not_produce_a_409(client, db):
    """Issue #74 asks for a lock-related 409; the PRD does not, so it is absent."""

    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    add_in_progress_attempt(db, exam.id)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code != 409


def test_the_route_reads_no_attempt_rows(client, db, monkeypatch):
    """No attempt lookup may decide whether a template question is deletable."""

    headers, template, question = seed(db)
    exam = make_exam_from_template(db, template, template.created_by_hr_user_id)
    add_in_progress_attempt(db, exam.id)

    statements: list[str] = []
    original_execute = db.execute

    def recording_execute(statement, *args, **kwargs):
        statements.append(str(statement))
        return original_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", recording_execute)

    response = delete(client, template.id, question.id, headers)

    assert response.status_code == 204
    assert not any("assessment_attempts" in text for text in statements)


def test_the_route_module_contains_no_lock_check():
    """A lock rule in the route would be an invented product requirement."""

    source = route_code()
    assert "assessment_attempts" not in source
    assert "AttemptStatus" not in source
    assert "In Progress" not in source
    assert "is_locked" not in source
    assert "attempt" not in source.lower()


# --- Router registration ---------------------------------------------------


def test_the_delete_route_is_registered_exactly_once():
    delete_routes = [
        route
        for route in app.routes
        if getattr(route, "path", "") == URL and "DELETE" in getattr(route, "methods", set())
    ]

    assert len(delete_routes) == 1


def test_the_endpoint_uses_the_expected_path_and_status():
    route = next(
        route
        for route in app.routes
        if getattr(route, "path", "") == URL and "DELETE" in getattr(route, "methods", set())
    )

    assert route.path == "/api/v1/exam-templates/{exam_template_id}/questions/{question_id}"
    assert route.status_code == 204
