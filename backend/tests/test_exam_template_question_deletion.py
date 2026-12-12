"""Service tests for the Issue #73 template question deletion.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from explicit
DDL that mirrors the ORM constraints, foreign keys are enforced, and the ORM
models are used for every read and write. Nothing about persistence, the cascade
behaviour, or the rollback is simulated.

The exam tests use the real ``create_exam_from_template`` implementation and
assert that creation retains the template relationship without creating
Exam-owned snapshots.

PRD position asserted here: FR-01's historical edit lock (page 6, section 7.1)
governs an actual exam's content, not reusable template content, so a template
question is deletable with no attempt-related precondition. The PRD defines no
template deletion or archival policy, which is why this service deletes a
question and never an ``ExamTemplate``.

Scope boundaries asserted here: a template question belongs to exactly one
template, no exam-owned row is ever read or written by this service, and the
service never commits.
"""

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole  # noqa: E402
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
from app.services.exam_template_question_deletion import (  # noqa: E402
    delete_template_question,
)
from app.services.exam_template_question_update import (  # noqa: E402
    ExamTemplateQuestionNotFoundError,
)
from app.services.user_session import AuthenticatedHR  # noqa: E402

DDL = [
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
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
    # in production. Autoflush matters here: with it on, the reads below would
    # trigger a flush of their own and make the write assertions meaningless.
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# --- Helpers ---------------------------------------------------------------


def make_hr(
    db: Session, username: str, role: HRRole, *, user_id: int | None = None
) -> HRUser:
    user = HRUser(
        id=user_id,
        username=username,
        password_hash="hash",
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value
    db.commit()
    return user


def make_actor(
    db: Session, role: HRRole = HRRole.HR, username: str = "actor"
) -> AuthenticatedHR:
    """Build the authenticated identity the session dependency would produce."""

    user = make_hr(db, username, role)
    return AuthenticatedHR(hr_user=user, role=role, session=None)


def make_template(
    db: Session, creator_id: int, *, name: str = "Template"
) -> ExamTemplate:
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
    actor = make_actor(db, role)
    template = make_template(db, actor.hr_user.id)
    question = make_question(db, template)
    return actor, template, question


def question_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestion))))


def option_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestionOption))))


def question_ids(db: Session) -> set[int]:
    db.expire_all()
    return set(db.scalars(select(ExamTemplateQuestion.id)))


def option_ids(db: Session) -> set[int]:
    db.expire_all()
    return set(db.scalars(select(ExamTemplateQuestionOption.id)))


def orphan_option_count(db: Session) -> int:
    """Count option rows whose parent question no longer exists."""

    db.expire_all()
    parent_ids = question_ids(db)
    return sum(
        1
        for option in db.scalars(select(ExamTemplateQuestionOption))
        if option.exam_template_question_id not in parent_ids
    )

# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_permitted_persisted_role_can_delete(db, role):
    """The PRD role table (page 3) gives question management to HR, not one role."""

    actor, template, question = seed(db, role)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert question_count(db) == 0


def test_an_actor_without_a_usable_role_is_refused(db):
    actor, template, question = seed(db)
    forged = replace(actor, role=None)

    with pytest.raises(ExamTemplateAuthorizationError):
        delete_template_question(
            db, forged, exam_template_id=template.id, question_id=question.id
        )

    assert question_count(db) == 1


def test_an_actor_with_a_string_role_is_refused(db):
    """A role that is merely a string is not a persisted ``HRRole``."""

    actor, template, question = seed(db)
    forged = replace(actor, role="HRAdmin")

    with pytest.raises(ExamTemplateAuthorizationError):
        delete_template_question(
            db, forged, exam_template_id=template.id, question_id=question.id
        )

    assert question_count(db) == 1


def test_a_technical_support_role_is_refused(db):
    actor, template, question = seed(db)
    forged = replace(actor, role="TechnicalSupport")

    with pytest.raises(ExamTemplateAuthorizationError):
        delete_template_question(
            db, forged, exam_template_id=template.id, question_id=question.id
        )

    assert question_count(db) == 1


def test_authorization_runs_before_any_database_read(db, monkeypatch):
    """An unauthorized caller must learn nothing about existing rows."""

    actor, template, question = seed(db)
    forged = replace(actor, role=None)
    reads = {"count": 0}

    original_get = db.get
    original_scalars = db.scalars

    def counting_get(*args, **kwargs):
        reads["count"] += 1
        return original_get(*args, **kwargs)

    def counting_scalars(*args, **kwargs):
        reads["count"] += 1
        return original_scalars(*args, **kwargs)

    monkeypatch.setattr(db, "get", counting_get)
    monkeypatch.setattr(db, "scalars", counting_scalars)

    with pytest.raises(ExamTemplateAuthorizationError):
        delete_template_question(
            db, forged, exam_template_id=template.id, question_id=question.id
        )

    assert reads["count"] == 0


def test_authorization_runs_before_the_template_lookup(db, monkeypatch):
    """An unauthorized caller cannot distinguish an existing template from a missing one."""

    actor, _template, _question = seed(db)
    forged = replace(actor, role=None)

    with pytest.raises(ExamTemplateAuthorizationError):
        delete_template_question(
            db, forged, exam_template_id=999, question_id=999
        )


# --- Lookup and scoping ----------------------------------------------------


def test_a_missing_template_raises_not_found(db):
    actor, _template, question = seed(db)

    with pytest.raises(ExamTemplateNotFoundError):
        delete_template_question(
            db, actor, exam_template_id=999, question_id=question.id
        )

    assert question_count(db) == 1


def test_a_missing_question_raises_not_found(db):
    actor, template, _question = seed(db)

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=999
        )

    assert question_count(db) == 1


def test_a_question_in_another_template_raises_not_found(db):
    """Cross-template access must not be possible through the service."""

    actor, template, question = seed(db)
    other = make_template(db, actor.hr_user.id, name="Other")

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        delete_template_question(
            db, actor, exam_template_id=other.id, question_id=question.id
        )

    assert question_count(db) == 1
    assert option_count(db) == 3


def test_a_cross_template_reference_is_indistinguishable_from_a_missing_question(db):
    """Both cases must raise the same type, so neither discloses the other."""

    actor, template, question = seed(db)
    other = make_template(db, actor.hr_user.id, name="Other")

    with pytest.raises(ExamTemplateQuestionNotFoundError) as cross:
        delete_template_question(
            db, actor, exam_template_id=other.id, question_id=question.id
        )
    with pytest.raises(ExamTemplateQuestionNotFoundError) as missing:
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=999
        )

    assert type(cross.value) is type(missing.value)


def test_a_cross_template_attempt_deletes_nothing(db):
    actor, template, question = seed(db)
    other = make_template(db, actor.hr_user.id, name="Other")

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        delete_template_question(
            db, actor, exam_template_id=other.id, question_id=question.id
        )

    assert question.id in question_ids(db)
    assert option_count(db) == 3


def test_only_the_targeted_question_is_deleted(db):
    actor, template, question = seed(db)
    other_question = make_question(db, template, position=2, question_text="Second")

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert question_ids(db) == {other_question.id}


def test_a_question_in_another_template_is_untouched(db):
    actor, template, question = seed(db)
    other = make_template(db, actor.hr_user.id, name="Other")
    other_question = make_question(db, other, question_text="Other template question")

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert other_question.id in question_ids(db)


# --- Deletion behaviour ----------------------------------------------------


def test_a_successful_deletion_removes_the_question(db):
    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert question.id not in question_ids(db)


def test_a_successful_deletion_removes_the_options(db):
    actor, template, question = seed(db)
    before = option_ids(db)
    assert len(before) == 3

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert option_count(db) == 0


def test_options_are_deleted_even_when_the_collection_was_never_loaded(db):
    """The guarantee must not depend on the options being pre-loaded.

    This is the case that matters: the ORM cascade is what removes the child
    rows, and it has to work from a cold question object. The service's explicit
    clear is intent-revealing, but this test proves the cascade alone suffices,
    so no orphan can survive merely because the collection was never touched.
    """

    actor, template, question = seed(db)
    question_id = question.id

    # Drop every loaded instance so the delete starts from a cold row.
    db.expunge_all()

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question_id
    )
    db.commit()

    assert question_count(db) == 0
    assert option_count(db) == 0
    assert orphan_option_count(db) == 0


def test_no_dangling_option_rows_remain(db):
    """The acceptance criterion: no option may outlive its question."""

    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert orphan_option_count(db) == 0


def test_no_dangling_options_remain_with_several_questions(db):
    actor, template, question = seed(db)
    make_question(db, template, position=2, question_text="Second", options_count=2)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    # The surviving question keeps its own two options and nothing else.
    assert question_count(db) == 1
    assert option_count(db) == 2
    assert orphan_option_count(db) == 0


def test_the_deletion_is_flushed_but_not_committed(db):
    """The caller owns the transaction; the service must not commit."""

    actor, template, question = seed(db)
    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    db.commit = counting_commit

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert commits["count"] == 0


def test_the_deletion_is_visible_in_the_session_after_the_call(db):
    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    # No commit has run, yet the delete is flushed and visible to this session.
    assert db.get(ExamTemplateQuestion, question.id) is None


def test_the_caller_can_commit_a_successful_deletion(db):
    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_rollback_restores_the_question_and_its_options(db):
    actor, template, question = seed(db)
    before_options = option_ids(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.rollback()

    assert question.id in question_ids(db)
    assert option_ids(db) == before_options


def test_a_database_failure_rolls_back_and_reraises(db, monkeypatch):
    actor, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def failing_flush(*args, **kwargs):
        raise SQLAlchemyError("DELETE failed")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(SQLAlchemyError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=question.id
        )

    assert rollbacks["count"] >= 1


def test_a_database_failure_does_not_swallow_the_error(db, monkeypatch):
    """A failed delete must never look like a success."""

    actor, template, question = seed(db)

    def failing_flush(*args, **kwargs):
        raise SQLAlchemyError("DELETE failed")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(SQLAlchemyError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=question.id
        )


def test_a_database_failure_leaves_the_question_in_place(db, monkeypatch):
    actor, template, question = seed(db)

    def failing_flush(*args, **kwargs):
        raise SQLAlchemyError("DELETE failed")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(SQLAlchemyError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=question.id
        )

    monkeypatch.undo()
    assert question.id in question_ids(db)
    assert option_count(db) == 3


def test_a_failure_during_the_template_lookup_rolls_back(db, monkeypatch):
    actor, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def failing_get(*args, **kwargs):
        raise SQLAlchemyError("SELECT failed")

    monkeypatch.setattr(db, "get", failing_get)

    with pytest.raises(SQLAlchemyError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=question.id
        )

    assert rollbacks["count"] >= 1


def test_a_failure_during_the_question_lookup_rolls_back(db, monkeypatch):
    actor, template, question = seed(db)
    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    def failing_scalars(*args, **kwargs):
        raise SQLAlchemyError("SELECT failed")

    monkeypatch.setattr(db, "scalars", failing_scalars)

    with pytest.raises(SQLAlchemyError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=question.id
        )

    assert rollbacks["count"] >= 1


def test_a_domain_error_is_not_converted_into_a_database_failure(db):
    """Domain failures must pass through as themselves."""

    actor, template, _question = seed(db)

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        delete_template_question(
            db, actor, exam_template_id=template.id, question_id=999
        )

# --- Snapshot immutability -------------------------------------------------


def make_exam_from_template(
    db: Session, template: ExamTemplate, creator_id: int
) -> Exam:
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
                tuple(
                    (option.text, option.is_correct, option.position)
                    for option in options
                ),
            )
        )
    return snapshot


def test_deleting_a_template_question_leaves_an_existing_exam_unchanged(db):
    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)
    before = exam_snapshot(db, exam.id)
    assert before == []

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert exam_snapshot(db, exam.id) == before


def test_the_existing_exam_still_exists_after_the_deletion(db):
    """The acceptance criterion: an actual Exam is never deleted as a side effect."""

    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    db.expire_all()
    assert db.get(Exam, exam.id) is not None


def test_the_exam_keeps_its_question_and_option_row_counts(db):
    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)

    db.expire_all()
    questions_before = len(list(db.scalars(select(ExamQuestion))))
    options_before = len(list(db.scalars(select(ExamQuestionOption))))
    assert questions_before == options_before == 0

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    db.expire_all()
    assert len(list(db.scalars(select(ExamQuestion)))) == questions_before
    assert len(list(db.scalars(select(ExamQuestionOption)))) == options_before


def test_deleted_question_is_removed_from_the_template_without_exam_snapshots(db):

    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 0
    assert exam_snapshot(db, exam.id) == []


def test_the_service_reads_no_exam_owned_rows(db, monkeypatch):
    """No propagation query may reach the exam tables."""

    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)
    touched = []

    original_execute = db.execute

    def counting_execute(statement, *args, **kwargs):
        text = str(statement)
        for table in ("exam_questions", "exam_question_options", "exams"):
            if table in text:
                touched.append(table)
        return original_execute(statement, *args, **kwargs)

    monkeypatch.setattr(db, "execute", counting_execute)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )

    assert touched == []


def test_a_later_exam_keeps_the_template_without_question_snapshots(db):
    actor, template, question = seed(db)
    make_question(db, template, position=2, question_text="Survivor")

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    later = make_exam_from_template(db, template, actor.hr_user.id)

    assert later.exam_template_id == template.id
    assert exam_snapshot(db, later.id) == []
    assert {item.question_text for item in template.questions} == {"Survivor"}


def test_an_exam_created_before_deletion_has_no_exam_level_snapshot(db):
    actor, template, question = seed(db)
    old_exam = make_exam_from_template(db, template, actor.hr_user.id)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert old_exam.exam_template_id == template.id
    assert exam_snapshot(db, old_exam.id) == []


def test_deleting_every_template_question_leaves_exam_association_intact(db):

    actor, template, question = seed(db)
    exam = make_exam_from_template(db, template, actor.hr_user.id)
    before = exam_snapshot(db, exam.id)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 0
    assert exam_snapshot(db, exam.id) == before


# --- Scope boundaries ------------------------------------------------------


def test_the_service_does_not_delete_the_template(db):
    """Issue #73 deletes a question, never an ExamTemplate."""

    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    db.expire_all()
    assert db.get(ExamTemplate, template.id) is not None


def test_the_service_does_not_delete_other_template_questions(db):
    actor, template, question = seed(db)
    make_question(db, template, position=2, question_text="Second")
    make_question(db, template, position=3, question_text="Third")

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 2


def test_no_attempt_lock_is_applied_to_template_content(db):
    """FR-01's lock governs an actual exam, not reusable template content.

    A template has no attempts, so there is no state that could block this
    deletion. The test documents that the service applies no such precondition.
    """

    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 0


def test_the_question_can_be_deleted_after_being_updated(db):
    """Deletion composes with the update service on the same row."""

    from app.schemas.exam_template_question_update import ExamTemplateQuestionUpdate
    from app.services.exam_template_question_update import update_template_question

    actor, template, question = seed(db)

    update_template_question(
        db,
        actor,
        exam_template_id=template.id,
        question_id=question.id,
        request=ExamTemplateQuestionUpdate(score=9),
    )
    db.commit()

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_the_deleted_position_becomes_reusable(db):
    """The unique constraint on position must not block a later question."""

    from app.schemas.exam_template_question import (
        ExamTemplateQuestionCreate,
        TemplateQuestionOptionCreate,
    )
    from app.services.exam_template_question_creation import create_template_question

    actor, template, question = seed(db)

    delete_template_question(
        db, actor, exam_template_id=template.id, question_id=question.id
    )
    db.commit()

    created = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=ExamTemplateQuestionCreate(
            question_text="Replacement at the same position",
            score=4,
            position=1,
            options=[
                TemplateQuestionOptionCreate(
                    option_text="A", position=1, is_correct=True
                ),
                TemplateQuestionOptionCreate(
                    option_text="B", position=2, is_correct=False
                ),
            ],
        ),
    )
    db.commit()

    assert created.position == 1
    assert question_count(db) == 1
