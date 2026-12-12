"""API tests for the Issue #77 exam publication endpoint.

The endpoint is exercised through a real ``TestClient`` over the production
router registered in ``app.main``, with only the database session replaced by an
in-memory SQLite session. Every request therefore runs the real authentication
dependency, the real ``ExamResponse`` schema, and the real Issue #76
``publish_exam`` service; nothing about the lifecycle gate, the FR-08 validation,
or the ``Created -> Published`` transition is simulated.

The SQLite schema mirrors the constraints the migrations put on ``exams``,
``exam_questions``, ``exam_question_options``, and ``exam_invitations``. Foreign
keys are enforced so a missing creator fails the same way it fails in production.

Why the DDL is written by hand
------------------------------
``Base.metadata.create_all()`` must not be used here, for the reason recorded in
``test_exam_publication_validation.py``: the production schema enforces "at most
one correct option per question" with a **partial** unique index, and SQLite
compiles that index without its ``WHERE`` clause, turning it into a full unique
index on ``exam_question_id`` that would reject every question's second option.
The DDL below therefore omits that index.

Assertions are made on observable HTTP responses and on persisted rows. Where a
behaviour is not observable that way, the test says so and asserts the documented
contract directly instead.
"""

import ast
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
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
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.hr_user import HRUser  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.services.exam_publication import (  # noqa: E402
    ExamPublishIneligibleStateError,
    ExamPublishNotFoundError,
    ExamPublishValidationFailedError,
)
from app.services.exam_publication_validation import (  # noqa: E402
    ExamPublicationValidation,
    ExamPublicationViolation,
    ExamPublicationViolationCode,
)
from app.services.user_session import issue_session  # noqa: E402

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
    "CREATE TABLE candidates (id INTEGER PRIMARY KEY AUTOINCREMENT)",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id))",
    "CREATE TABLE exam_template_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_template_id INTEGER NOT NULL, "
    "question_text TEXT NOT NULL, position INTEGER NOT NULL, score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id) ON DELETE CASCADE, "
    "UNIQUE(exam_template_id, position))",
    "CREATE TABLE exam_template_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_template_question_id INTEGER NOT NULL, "
    "option_text TEXT NOT NULL, position INTEGER NOT NULL, is_correct BOOLEAN NOT NULL, "
    "created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(exam_template_question_id) REFERENCES exam_template_questions(id) "
    "ON DELETE CASCADE, UNIQUE(exam_template_question_id, position))",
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
        connection.exec_driver_sql("INSERT INTO candidates (id) VALUES (1)")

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
    duration_minutes: int = 25,
    available_from: datetime = AVAILABLE_FROM,
    available_until: datetime = AVAILABLE_UNTIL,
    created_by_hr_user_id: int = 1,
    status: ExamStatus = ExamStatus.CREATED,
) -> Exam:
    db.execute(
        text(
            "INSERT INTO exam_templates (name, created_by_hr_user_id) "
            "VALUES (:name, :hr_id)"
        ),
        {"name": f"{name} Template", "hr_id": created_by_hr_user_id},
    )
    template_id = db.execute(text("SELECT last_insert_rowid()")).scalar_one()
    exam = Exam(
        name=name,
        exam_template_id=template_id,
        duration_minutes=duration_minutes,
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

    db.execute(
        text(
            "INSERT INTO exam_template_questions "
            "(exam_template_id, question_text, position, score) "
            "VALUES (:template_id, :text, 1, :score)"
        ),
        {
            "template_id": exam.exam_template_id,
            "text": text_value,
            "score": score,
        },
    )
    question_id = db.execute(text("SELECT last_insert_rowid()")).scalar_one()

    for position, (option_text, is_correct) in enumerate(options, start=1):
        db.execute(
            text(
                "INSERT INTO exam_template_question_options "
                "(exam_template_question_id, option_text, is_correct, position) "
                "VALUES (:question_id, :text, :correct, :position)"
            ),
            {
                "question_id": question_id,
                "text": option_text,
                "correct": is_correct,
                "position": position,
            },
        )
    db.commit()
    return db.scalars(
        select(ExamTemplateQuestion).where(ExamTemplateQuestion.id == question_id)
    ).one()


def stored_exam(db: Session, exam_id: int = 1) -> Exam:
    """A fresh read of persisted state, not the identity map of the request."""

    db.expire_all()
    return db.scalars(select(Exam).where(Exam.id == exam_id)).one()


def seed_actor_and_exam(
    db: Session,
    *,
    role: HRRole = HRRole.HR,
    valid: bool = True,
    status: ExamStatus = ExamStatus.CREATED,
) -> tuple[dict[str, str], Exam]:
    actor, headers = hr_actor(db, role)
    exam = make_exam(db, created_by_hr_user_id=actor.id, status=status)
    if valid:
        make_question(db, exam)
    return headers, exam


def publish_url(exam_id: int) -> str:
    return f"{URL}/{exam_id}/publication"


# ---------------------------------------------------------------------------
# Successful publication
# ---------------------------------------------------------------------------


def test_publishing_a_valid_exam_returns_200_and_published_status(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == exam.id
    assert body["status"] == "Published"


def test_successful_publication_persists_the_status(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    client.post(publish_url(exam.id), headers=headers)

    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_successful_response_carries_the_full_exam_representation(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.post(publish_url(exam.id), headers=headers)

    body = response.json()
    assert set(body) == {
        "id",
        "name",
        "exam_template_id",
        "duration_minutes",
        "available_from",
        "available_until",
        "status",
    }
    assert body["name"] == "20261201"
    assert body["exam_template_id"] == exam.exam_template_id
    assert body["duration_minutes"] == 25


def test_publication_does_not_expose_question_or_option_content(client, db) -> None:
    """NFR-08: question text, option text, and answer keys stay out of responses."""

    headers, exam = seed_actor_and_exam(db)

    response = client.post(publish_url(exam.id), headers=headers)

    raw = response.text
    assert "What is 2 + 2?" not in raw
    assert "is_correct" not in raw
    assert "score" not in raw


def test_publication_by_each_hr_role_succeeds(client, db) -> None:
    """All three persisted HR roles may publish, per the Issue #37 reading."""

    for index, role in enumerate(
        (HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT), start=1
    ):
        actor = make_hr(db, f"publisher{index}", role)
        headers = auth_header(db, actor)
        exam = make_exam(db, name=f"role-{index}", created_by_hr_user_id=actor.id)
        make_question(db, exam)

        response = client.post(publish_url(exam.id), headers=headers)

        assert response.status_code == 200, role
        assert response.json()["status"] == "Published"


def test_publication_is_not_restricted_to_the_creating_hr_user(client, db) -> None:
    """The PRD does not make publication conditional on who created the exam."""

    creator = make_hr(db, "creator", HRRole.HR)
    other = make_hr(db, "other", HRRole.HR)
    exam = make_exam(db, created_by_hr_user_id=creator.id)
    make_question(db, exam)

    response = client.post(publish_url(exam.id), headers=auth_header(db, other))

    assert response.status_code == 200
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


# ---------------------------------------------------------------------------
# Authentication and authorization
# ---------------------------------------------------------------------------


def test_missing_credentials_are_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.post(publish_url(exam.id))

    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_malformed_authorization_header_is_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.post(
        publish_url(exam.id), headers={"Authorization": "Basic abc"}
    )

    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_technical_support_cannot_publish_an_exam(client, db) -> None:
    _, exam = seed_actor_and_exam(db)
    technical = make_technical(db, "tech.only")

    response = client.post(
        publish_url(exam.id), headers=technical_header(db, technical)
    )

    # Technical Support is a staff identity type, not an HR role, so the HR
    # authentication dependency rejects it before the handler runs.
    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_an_unknown_bearer_token_is_rejected(client, db) -> None:
    _, exam = seed_actor_and_exam(db)

    response = client.post(
        publish_url(exam.id), headers={"Authorization": "Bearer not-a-real-token"}
    )

    assert response.status_code == 401
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Missing exam
# ---------------------------------------------------------------------------


def test_missing_exam_returns_404(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.post(publish_url(999), headers=headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam not found"


def test_missing_exam_response_does_not_echo_the_requested_id(client, db) -> None:
    headers, _ = seed_actor_and_exam(db)

    response = client.post(publish_url(424242), headers=headers)

    assert "424242" not in response.text


# ---------------------------------------------------------------------------
# Ineligible lifecycle state
# ---------------------------------------------------------------------------


def test_already_published_exam_returns_409(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.PUBLISHED)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 409
    assert response.json()["detail"] == "Exam is not eligible for publication"
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_cancelled_exam_returns_409(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, status=ExamStatus.CANCELLED)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 409
    assert stored_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_ineligible_response_does_not_report_the_current_status(client, db) -> None:
    """The 409 detail is fixed, so a client cannot branch on the status value."""

    headers, exam = seed_actor_and_exam(db, status=ExamStatus.CANCELLED)

    response = client.post(publish_url(exam.id), headers=headers)

    assert "Cancelled" not in response.text
    assert "Published" not in response.text


def test_second_publication_request_returns_409(client, db) -> None:
    """The repeat case: the service rejects it, and the route reports 409.

    The approved PRD does not settle repeated publication. This asserts the
    service's conservative behaviour is surfaced faithfully, not that the PRD
    mandates it.
    """

    headers, exam = seed_actor_and_exam(db)

    first = client.post(publish_url(exam.id), headers=headers)
    second = client.post(publish_url(exam.id), headers=headers)

    assert first.status_code == 200
    assert second.status_code == 409
    assert stored_exam(db, exam.id).status is ExamStatus.PUBLISHED


# ---------------------------------------------------------------------------
# Publication validation failures
# ---------------------------------------------------------------------------


def test_exam_with_no_questions_returns_422_with_structured_detail(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    body = response.json()["detail"]
    assert body["message"] == "Exam failed publication validation"
    codes = {violation["code"] for violation in body["violations"]}
    assert ExamPublicationViolationCode.NO_QUESTIONS.value in codes


def test_validation_failure_returns_every_violation(client, db) -> None:
    """FR-08 shows the errors to HR, who needs the whole list in one pass."""

    headers, exam = seed_actor_and_exam(db, valid=False)
    make_question(
        db,
        exam,
        text_value="   ",
        score=0,
        options=[("4", False)],
    )

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    codes = {
        violation["code"] for violation in response.json()["detail"]["violations"]
    }
    assert {
        ExamPublicationViolationCode.QUESTION_TEXT_EMPTY.value,
        ExamPublicationViolationCode.QUESTION_SCORE_NOT_POSITIVE.value,
        ExamPublicationViolationCode.QUESTION_OPTION_COUNT.value,
        ExamPublicationViolationCode.QUESTION_CORRECT_OPTION_COUNT.value,
    } <= codes


def test_validation_violation_carries_the_offending_question_id(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)
    question = make_question(db, exam, options=[("4", False), ("5", False)])

    response = client.post(publish_url(exam.id), headers=headers)

    violations = response.json()["detail"]["violations"]
    question_ids = {violation["question_id"] for violation in violations}
    assert question.id in question_ids


def test_exam_level_violation_carries_a_null_question_id(client, db, monkeypatch) -> None:
    """An exam-level violation must serialize with ``question_id: null``.

    A real exam-level violation cannot be persisted through this fixture: the
    ``exams`` table's own CHECK constraints reject an out-of-range duration and an
    inverted window, which is exactly why Issue #75 tests those rules at the
    validator boundary. So the violation is constructed and handed to the route
    through the real ``ExamPublishValidationFailedError``, which is what the route
    actually serializes.
    """

    headers, exam = seed_actor_and_exam(db)

    def raise_validation(*_args, **_kwargs):
        raise ExamPublishValidationFailedError(
            "Exam 1 failed publication validation",
            validation=_validation_with(
                exam.id,
                ExamPublicationViolation(
                    code=ExamPublicationViolationCode.EXAM_DURATION_OUT_OF_RANGE,
                    question_id=None,
                    detail="Exam duration must be between 20 and 25 minutes",
                ),
            ),
        )

    monkeypatch.setattr(exams_module, "publish_exam", raise_validation)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    violations = response.json()["detail"]["violations"]
    assert len(violations) == 1
    assert violations[0]["code"] == "exam_duration_out_of_range"
    assert violations[0]["question_id"] is None


def test_validation_failure_does_not_expose_question_text(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)
    make_question(db, exam, text_value="SECRET-QUESTION-TEXT", options=[("4", False)])

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    assert "SECRET-QUESTION-TEXT" not in response.text


def test_validation_failure_does_not_expose_option_text(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)
    make_question(db, exam, options=[("SECRET-OPTION-TEXT", False), ("b", False)])

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    assert "SECRET-OPTION-TEXT" not in response.text


def test_validation_failure_leaves_the_exam_created(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)

    client.post(publish_url(exam.id), headers=headers)

    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_validation_failure_does_not_expose_internal_wording(client, db) -> None:
    """The service's own exception message must not be echoed."""

    headers, exam = seed_actor_and_exam(db, valid=False)

    response = client.post(publish_url(exam.id), headers=headers)

    assert "failed publication validation" not in response.text.lower().replace(
        "exam failed publication validation", ""
    )


# ---------------------------------------------------------------------------
# No side effects
# ---------------------------------------------------------------------------


def test_publication_creates_no_invitation(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    client.post(publish_url(exam.id), headers=headers)

    count = db.execute(text("SELECT COUNT(*) FROM exam_invitations")).scalar_one()
    assert count == 0


def test_failed_publication_creates_no_invitation(client, db) -> None:
    headers, exam = seed_actor_and_exam(db, valid=False)

    client.post(publish_url(exam.id), headers=headers)

    count = db.execute(text("SELECT COUNT(*) FROM exam_invitations")).scalar_one()
    assert count == 0


def test_publication_does_not_create_candidate_snapshot_rows(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)
    statements = []

    def collect_inserts(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("INSERT"):
            statements.append(statement.lower())

    event.listen(db.get_bind(), "before_cursor_execute", collect_inserts)

    client.post(publish_url(exam.id), headers=headers)

    event.remove(db.get_bind(), "before_cursor_execute", collect_inserts)
    assert not any(
        "insert into exam_questions" in statement
        or "insert into exam_question_options" in statement
        for statement in statements
    )
    assert db.execute(
        text("SELECT COUNT(*) FROM exam_invitations")
    ).scalar_one() == 0


def test_publication_changes_only_the_status_column(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    client.post(publish_url(exam.id), headers=headers)

    persisted = stored_exam(db, exam.id)
    assert persisted.status is ExamStatus.PUBLISHED
    assert persisted.name == "20261201"
    assert persisted.duration_minutes == 25


# ---------------------------------------------------------------------------
# Delegation to the Issue #76 service
# ---------------------------------------------------------------------------


def test_route_delegates_to_the_issue_76_service(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    calls: list[int] = []
    original = exams_module.publish_exam

    def spy(session, *, exam_id):
        calls.append(exam_id)
        return original(session, exam_id=exam_id)

    monkeypatch.setattr(exams_module, "publish_exam", spy)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 200
    assert calls == [exam.id]


def test_route_does_not_call_the_template_question_deletion_service(
    client, db, monkeypatch
) -> None:
    """Issue #77 explicitly forbids delegating to Issue #73's deletion service."""

    headers, exam = seed_actor_and_exam(db)

    import app.services.exam_template_question_deletion as deletion_module

    def forbidden(*_args, **_kwargs):
        raise AssertionError("publication must not delete template questions")

    monkeypatch.setattr(
        deletion_module, "delete_exam_template_question", forbidden, raising=False
    )

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 200


def test_route_does_not_import_publication_validation_directly() -> None:
    """The route must not duplicate validation logic, including its imports.

    A static check is stronger than a runtime one: it fails the moment someone
    adds the import, before any test data could mask the duplication.
    """

    module_path = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "exams.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))

    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)

    assert not [
        name for name in imported if "exam_publication_validation" in name
    ]


def test_route_does_not_write_the_status_column() -> None:
    """The lifecycle transition belongs to the service, not the handler."""

    module_path = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "exams.py"
    )
    source = module_path.read_text(encoding="utf-8")

    assert "ExamStatus.PUBLISHED" not in source
    assert "exam.status =" not in source


def test_publication_handler_does_not_query_questions_or_invitations() -> None:
    """No content read or invitation write inside the publication handler.

    The check is scoped to the handler's own body rather than the whole module.
    ``exams.py`` also hosts the Issue #84 candidate-registration route, which
    legitimately imports the candidate schemas and the Issue #80 registration
    service. Scanning module-level imports would therefore fail on a correct
    module, so the assertions below inspect only what the publication handler
    itself references and calls.
    """

    module_path = (
        Path(__file__).resolve().parents[1] / "app" / "api" / "v1" / "exams.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))

    handler = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "publish_exam_route"
    )

    referenced: list[str] = []
    for node in ast.walk(handler):
        if isinstance(node, ast.Name):
            referenced.append(node.id)
        elif isinstance(node, ast.Attribute):
            referenced.append(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            referenced.append(node.func.id)

    forbidden = (
        "ExamQuestion",
        "ExamQuestionOption",
        "ExamInvitation",
        "Candidate",
        "AssessmentAttempt",
        "register_candidate_for_exam",
    )
    assert not [name for name in referenced if name in forbidden]
    # The only service the publication handler may call is the publication one.
    assert "publish_exam" in referenced


# ---------------------------------------------------------------------------
# Unexpected and persistence failures
# ---------------------------------------------------------------------------


def test_unexpected_service_failure_is_not_disguised_as_a_client_error(
    client, db, monkeypatch
) -> None:
    """An unknown defect propagates unchanged; it is never mapped to a 4xx/5xx.

    The route's ``except Exception`` arm rolls back and re-raises, so the server's
    own error handling decides what the client sees. That is the documented
    contract, so this asserts the propagation rather than a response body: a
    translated response here would mean the route had started guessing at
    failures it does not understand.
    """

    headers, exam = seed_actor_and_exam(db)

    def explode(*_args, **_kwargs):
        raise RuntimeError("internal detail that must not leak")

    monkeypatch.setattr(exams_module, "publish_exam", explode)

    with pytest.raises(RuntimeError, match="internal detail"):
        client.post(publish_url(exam.id), headers=headers)

    # The rollback still ran, so no partial publication survives the failure.
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_persistence_failure_returns_500_with_generic_detail(
    client, db, monkeypatch
) -> None:
    headers, exam = seed_actor_and_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def explode(*_args, **_kwargs):
        raise Boom("driver said something internal")

    monkeypatch.setattr(exams_module, "publish_exam", explode)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Exam could not be published"
    assert "driver said something internal" not in response.text


def test_persistence_failure_leaves_the_exam_created(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def explode(*_args, **_kwargs):
        raise Boom("boom")

    monkeypatch.setattr(exams_module, "publish_exam", explode)

    client.post(publish_url(exam.id), headers=headers)

    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_commit_failure_rolls_back_and_returns_500(client, db, monkeypatch) -> None:
    """A failure at the route's own commit must not leave a published exam."""

    headers, exam = seed_actor_and_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_commit():
        raise Boom("commit exploded")

    monkeypatch.setattr(db, "commit", failing_commit)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 500
    assert response.json()["detail"] == "Exam could not be published"


def test_domain_errors_are_not_reported_as_server_errors(client, db) -> None:
    """A 404 and a 409 must not be swallowed by the generic SQLAlchemyError arm."""

    headers, _ = seed_actor_and_exam(db)

    not_found = client.post(publish_url(999), headers=headers)
    assert not_found.status_code == 404

    cancelled = make_exam(db, name="cancelled", status=ExamStatus.CANCELLED)
    conflict = client.post(publish_url(cancelled.id), headers=headers)
    assert conflict.status_code == 409


# ---------------------------------------------------------------------------
# Error mapping is exercised through the real domain exceptions
# ---------------------------------------------------------------------------


def test_not_found_error_maps_to_404(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_not_found(*_args, **_kwargs):
        raise ExamPublishNotFoundError("Exam 1 does not exist")

    monkeypatch.setattr(exams_module, "publish_exam", raise_not_found)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 404
    assert response.json()["detail"] == "Exam not found"


def test_ineligible_error_maps_to_409(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_ineligible(*_args, **_kwargs):
        raise ExamPublishIneligibleStateError(
            "Exam 1 is Cancelled and cannot be published",
            current_status=ExamStatus.CANCELLED,
        )

    monkeypatch.setattr(exams_module, "publish_exam", raise_ineligible)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 409
    # The service message names the status; the response must not.
    assert "Cancelled" not in response.text


def test_validation_error_maps_to_422(client, db, monkeypatch) -> None:
    headers, exam = seed_actor_and_exam(db)

    def raise_validation(*_args, **_kwargs):
        raise ExamPublishValidationFailedError(
            "Exam 1 failed publication validation",
            validation=_empty_validation(exam.id),
        )

    monkeypatch.setattr(exams_module, "publish_exam", raise_validation)

    response = client.post(publish_url(exam.id), headers=headers)

    assert response.status_code == 422
    assert response.json()["detail"]["violations"] == []


def _empty_validation(exam_id: int):
    return ExamPublicationValidation(exam_id=exam_id, violations=())


def _validation_with(exam_id: int, *violations):
    return ExamPublicationValidation(exam_id=exam_id, violations=violations)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def test_publication_route_is_registered_on_the_production_app() -> None:
    paths = {route.path for route in app.routes}
    assert "/api/v1/exams/{exam_id}/publication" in paths


def test_publication_route_uses_post() -> None:
    for route in app.routes:
        if getattr(route, "path", None) == "/api/v1/exams/{exam_id}/publication":
            assert "POST" in route.methods
            return
    raise AssertionError("publication route not found")


def test_a_get_request_to_the_publication_route_is_not_allowed(client, db) -> None:
    headers, exam = seed_actor_and_exam(db)

    response = client.get(publish_url(exam.id), headers=headers)

    assert response.status_code == 405
    assert stored_exam(db, exam.id).status is ExamStatus.CREATED


def test_publication_does_not_accept_a_request_body(client, db) -> None:
    """The route takes no payload, so a client cannot supply a status or id."""

    headers, exam = seed_actor_and_exam(db)

    response = client.post(
        publish_url(exam.id),
        json={"status": "Published", "created_by_hr_user_id": 999},
        headers=headers,
    )

    # A body is simply ignored: the path id and the service decide everything.
    assert response.status_code == 200
    assert stored_exam(db, exam.id).created_by_hr_user_id != 999
