"""Service tests for read-only, template-scoped question listing."""

import os
import re
from dataclasses import replace

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import (  # noqa: E402
    ExamTemplateQuestionOption,
)
from app.models.hr_user import HRUser  # noqa: E402
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
)
from app.services.exam_template_question_listing import (  # noqa: E402
    list_template_questions,
)
from app.services.user_session import AuthenticatedHR  # noqa: E402

DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32))",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(name) >= 1))",
    "CREATE TABLE exam_template_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_template_id INTEGER NOT NULL, "
    "question_text TEXT NOT NULL, position INTEGER NOT NULL, score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), CHECK(score > 0), UNIQUE(exam_template_id, position))",
    "CREATE TABLE exam_template_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_template_question_id INTEGER NOT NULL, option_text TEXT NOT NULL, "
    "position INTEGER NOT NULL, is_correct BOOLEAN NOT NULL DEFAULT 0, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(exam_template_question_id) "
    "REFERENCES exam_template_questions(id) ON DELETE CASCADE, "
    "CHECK(position >= 1), UNIQUE(exam_template_question_id, position))",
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


def make_actor(db: Session, role: HRRole = HRRole.HR) -> AuthenticatedHR:
    user = HRUser(
        username=f"actor-{role.value}",
        password_hash="hash",
        first_name="HR",
        last_name="User",
        position="Recruiter",
        role=role.value,
    )
    db.add(user)
    db.commit()
    return AuthenticatedHR(hr_user=user, role=role, session=None)


def make_template(db: Session, actor: AuthenticatedHR, name: str = "Template"):
    template = ExamTemplate(name=name, created_by_hr_user_id=actor.hr_user.id)
    db.add(template)
    db.commit()
    return template


def make_question(
    db: Session,
    template: ExamTemplate,
    *,
    question_text: str,
    position: int,
    score: int = 5,
    image_reference: str | None = None,
    options: tuple[tuple[str, int, bool], ...] = (
        ("Option A", 1, True),
        ("Option B", 2, False),
    ),
) -> ExamTemplateQuestion:
    question = ExamTemplateQuestion(
        exam_template_id=template.id,
        question_text=question_text,
        position=position,
        score=score,
        image_reference=image_reference,
        options=[
            ExamTemplateQuestionOption(
                option_text=option_text,
                position=option_position,
                is_correct=is_correct,
            )
            for option_text, option_position, is_correct in options
        ],
    )
    db.add(question)
    db.commit()
    return question


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_all_hr_roles_can_list_template_questions(db, role):
    actor = make_actor(db, role)
    template = make_template(db, actor)
    make_question(db, template, question_text="Visible question", position=1)

    questions = list_template_questions(db, actor, exam_template_id=template.id)

    assert [question.question_text for question in questions] == ["Visible question"]


@pytest.mark.parametrize("role", ["candidate", "TechnicalSupport", None, object()])
def test_unauthorized_role_is_rejected_before_any_database_read(db, role):
    actor = make_actor(db)
    template = make_template(db, actor)
    forged_actor = replace(actor, role=role)
    statements: list[str] = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(db.get_bind(), "before_cursor_execute", capture)
    try:
        with pytest.raises(ExamTemplateAuthorizationError):
            list_template_questions(db, forged_actor, exam_template_id=template.id)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", capture)

    assert statements == []


def test_missing_template_raises_existing_domain_not_found_error(db):
    actor = make_actor(db)

    with pytest.raises(ExamTemplateNotFoundError):
        list_template_questions(db, actor, exam_template_id=987654)


def test_empty_template_returns_an_empty_list(db):
    actor = make_actor(db)
    template = make_template(db, actor)

    assert list_template_questions(db, actor, exam_template_id=template.id) == []


def test_listing_is_scoped_orders_questions_and_options_and_returns_all_fields(db):
    actor = make_actor(db)
    template = make_template(db, actor, "Requested")
    other_template = make_template(db, actor, "Other")
    make_question(
        db,
        template,
        question_text="Second by position",
        position=2,
        score=9,
        image_reference="opaque/image-reference",
        options=(("Third", 3, False), ("First", 1, True), ("Second", 2, False)),
    )
    make_question(
        db,
        template,
        question_text="First by position",
        position=1,
        image_reference=None,
    )
    make_question(
        db,
        other_template,
        question_text="Must not leak",
        position=1,
    )

    questions = list_template_questions(db, actor, exam_template_id=template.id)

    assert [question.question_text for question in questions] == [
        "First by position",
        "Second by position",
    ]
    first, second = questions
    assert (first.id, first.score, first.position, first.image_reference) == (
        db.query(ExamTemplateQuestion)
        .filter_by(exam_template_id=template.id, position=1)
        .one()
        .id,
        5,
        1,
        None,
    )
    assert (second.score, second.position, second.image_reference) == (
        9,
        2,
        "opaque/image-reference",
    )
    assert [(option.option_text, option.position, option.is_correct) for option in second.options] == [
        ("First", 1, True),
        ("Second", 2, False),
        ("Third", 3, False),
    ]
    assert len(questions) == 2
    assert "Must not leak" not in {question.question_text for question in questions}


def test_listing_is_read_only_and_never_queries_exam_snapshots_or_question_bank(db):
    actor = make_actor(db)
    template = make_template(db, actor)
    make_question(db, template, question_text="Template question", position=1)
    statements: list[str] = []
    commits: list[None] = []
    flushes: list[None] = []

    def capture(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    def committed(_session):
        commits.append(None)

    def flushed(_session, _flush_context, _instances):
        flushes.append(None)

    bind = db.get_bind()
    event.listen(bind, "before_cursor_execute", capture)
    event.listen(db, "after_commit", committed)
    event.listen(db, "before_flush", flushed)
    try:
        list_template_questions(db, actor, exam_template_id=template.id)
    finally:
        event.remove(bind, "before_cursor_execute", capture)
        event.remove(db, "after_commit", committed)
        event.remove(db, "before_flush", flushed)

    assert statements
    assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
    assert commits == []
    assert flushes == []
    tables = {
        name.lower()
        for statement in statements
        for name in re.findall(
            r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)", statement, re.IGNORECASE
        )
    }
    assert tables <= {
        "exam_templates",
        "exam_template_questions",
        "exam_template_question_options",
    }
    forbidden_tables = {
        "exams",
        "exam_questions",
        "exam_question_options",
        "questions",
        "question_options",
    }
    assert tables.isdisjoint(forbidden_tables)
    assert not db.new
    assert not db.dirty
    assert not db.deleted
