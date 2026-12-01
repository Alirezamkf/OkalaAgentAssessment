"""Service tests for the Issue #70 template question update.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from explicit
DDL that mirrors the ORM constraints, foreign keys are enforced, and the ORM
models are used for every read and write. Nothing about persistence, the option
rules, the rollback behaviour, or the snapshot copies is simulated.

The governing rules are FR-02 (page 6): a question has 2 to 6 text options,
exactly one correct option, a positive integer score, mandatory question text,
and an optional image. The service enforces them independently of the Issue #69
schema, so several tests build payloads with ``model_construct`` to bypass schema
validation and prove the service refuses them on its own.

The snapshot tests use the real ``create_exam_from_template`` implementation, not
a mocked assumption, so the immutability of exam-owned content is proven against
the actual copying code.

Scope boundaries asserted here: a template question belongs to exactly one
template, no exam-owned row is ever written by this service, and the service
never commits.
"""

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole  # noqa: E402
from app.models.exam import Exam  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.models.exam_template_question_option import (  # noqa: E402
    ExamTemplateQuestionOption,
)
from app.models.hr_user import HRUser  # noqa: E402
from app.models.hr_user_role import HRUserRole  # noqa: E402
from app.schemas.exam_template_question_update import (  # noqa: E402
    ExamTemplateQuestionUpdate,
    TemplateQuestionOptionUpdate,
)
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
    ExamTemplateQuestionUpdateError,
    _is_option_position_violation,
    _is_question_position_violation,
    update_template_question,
)
from app.services.hr_session import AuthenticatedHR  # noqa: E402

DDL = [
    "CREATE TABLE hr_users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "profile_image_reference VARCHAR(500))",
    "CREATE TABLE hr_user_roles ("
    "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL "
    "CHECK (role IN ('HR', 'HRAdmin', 'HRManagement')))",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL, "
    "description TEXT, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES hr_users(id), "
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
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES hr_users(id), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE exam_questions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "score INTEGER NOT NULL, "
    "image_reference VARCHAR(500), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "CHECK(score > 0), "
    "UNIQUE(id, exam_id))",
    "CREATE TABLE exam_question_options ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "exam_question_id INTEGER NOT NULL, "
    "text TEXT NOT NULL, "
    "is_correct BOOLEAN NOT NULL, "
    "position INTEGER NOT NULL, "
    "FOREIGN KEY(exam_question_id) REFERENCES exam_questions(id), "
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
    db: Session, username: str, role: HRRole, *, hr_user_id: int | None = None
) -> HRUser:
    user = HRUser(
        id=hr_user_id,
        username=username,
        password_hash="hash",
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    db.add(HRUserRole(hr_user_id=user.id, role=role))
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


def update_request(**overrides) -> ExamTemplateQuestionUpdate:
    """Build a schema-validated partial update payload."""

    return ExamTemplateQuestionUpdate.model_validate(dict(overrides))


def raw_update(**overrides) -> ExamTemplateQuestionUpdate:
    """Build a payload that bypasses schema validation.

    The service must not rely on its caller having validated anything, so the
    validation tests construct the object directly. ``model_construct`` records
    exactly the keys passed as the supplied-field set, which is what the service
    reads to decide what to write.
    """

    return ExamTemplateQuestionUpdate.model_construct(**overrides)


def raw_option(text_value: str, position: int, is_correct: bool):
    return TemplateQuestionOptionUpdate.model_construct(
        option_text=text_value, position=position, is_correct=is_correct
    )


def seed(db: Session, role: HRRole = HRRole.HR):
    actor = make_actor(db, role)
    template = make_template(db, actor.hr_user.id)
    return actor, template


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


def question_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestion))))


def option_count(db: Session) -> int:
    db.expire_all()
    return len(list(db.scalars(select(ExamTemplateQuestionOption))))


def call_update(db, actor, template, question, request):
    return update_template_question(
        db,
        actor,
        exam_template_id=template.id,
        question_id=question.id,
        request=request,
    )


# --- Partial updates: one field at a time ---------------------------------


def test_updates_only_the_question_text(db):
    actor, template = seed(db)
    question = make_question(db, template)

    updated = call_update(
        db, actor, template, question, update_request(question_text="Revised question")
    )

    assert updated.question_text == "Revised question"
    assert stored_question(db, question.id).question_text == "Revised question"


def test_updating_the_text_preserves_every_other_field(db):
    actor, template = seed(db)
    question = make_question(db, template, score=7, position=1, options_count=3)

    call_update(db, actor, template, question, update_request(question_text="New text"))

    stored = stored_question(db, question.id)
    assert stored.score == 7
    assert stored.position == 1
    assert stored.image_reference == "original.png"
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_updates_only_the_score(db):
    actor, template = seed(db)
    question = make_question(db, template, score=5)

    call_update(db, actor, template, question, update_request(score=12))

    assert stored_question(db, question.id).score == 12


def test_updating_the_score_preserves_the_text_and_options(db):
    actor, template = seed(db)
    question = make_question(db, template)

    call_update(db, actor, template, question, update_request(score=9))

    stored = stored_question(db, question.id)
    assert stored.question_text == "Original question"
    assert stored.image_reference == "original.png"
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_updates_only_the_image_reference(db):
    actor, template = seed(db)
    question = make_question(db, template, image_reference="original.png")

    call_update(
        db, actor, template, question, update_request(image_reference="replacement.png")
    )

    assert stored_question(db, question.id).image_reference == "replacement.png"


def test_clears_the_image_reference_with_an_explicit_null(db):
    actor, template = seed(db)
    question = make_question(db, template, image_reference="original.png")

    call_update(db, actor, template, question, update_request(image_reference=None))

    assert stored_question(db, question.id).image_reference is None


def test_an_omitted_image_reference_is_not_cleared(db):
    """The defect this guards against: omission written back as ``None``."""

    actor, template = seed(db)
    question = make_question(db, template, image_reference="original.png")

    call_update(db, actor, template, question, update_request(score=6))

    assert stored_question(db, question.id).image_reference == "original.png"


def test_updates_only_the_question_position(db):
    actor, template = seed(db)
    question = make_question(db, template, position=1)

    call_update(db, actor, template, question, update_request(position=5))

    assert stored_question(db, question.id).position == 5


def test_updates_several_fields_at_once(db):
    actor, template = seed(db)
    question = make_question(db, template)

    call_update(
        db,
        actor,
        template,
        question,
        update_request(question_text="Both changed", score=11, position=4),
    )

    stored = stored_question(db, question.id)
    assert stored.question_text == "Both changed"
    assert stored.score == 11
    assert stored.position == 4
    assert stored.image_reference == "original.png"


def test_question_text_is_trimmed_before_persisting(db):
    actor, template = seed(db)
    question = make_question(db, template)

    call_update(db, actor, template, question, update_request(question_text="  Padded  "))

    assert stored_question(db, question.id).question_text == "Padded"


def test_returns_the_flushed_question_with_its_options(db):
    actor, template = seed(db)
    question = make_question(db, template)

    updated = call_update(
        db, actor, template, question, update_request(question_text="Flushed")
    )

    assert updated.id == question.id
    assert updated.question_text == "Flushed"
    assert len(updated.options) == 3


# --- Empty payload ---------------------------------------------------------


def test_an_empty_payload_is_a_noop_that_returns_the_question(db):
    actor, template = seed(db)
    question = make_question(db, template, score=5)

    updated = call_update(db, actor, template, question, update_request())

    assert updated.id == question.id
    stored = stored_question(db, question.id)
    assert stored.question_text == "Original question"
    assert stored.score == 5
    assert stored.position == 1
    assert stored.image_reference == "original.png"
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_an_empty_payload_still_reports_a_missing_question(db):
    """The lookup runs before the no-op, so a bad id is not reported as success."""

    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        update_template_question(
            db,
            actor,
            exam_template_id=template.id,
            question_id=999,
            request=update_request(),
        )


def test_an_empty_payload_does_not_add_or_remove_options(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=4)

    call_update(db, actor, template, question, update_request())

    assert option_count(db) == 4


# --- Option replacement ----------------------------------------------------


def test_replaces_the_complete_option_collection(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    call_update(
        db,
        actor,
        template,
        question,
        update_request(options=option_data(2, correct_index=1, prefix="New")),
    )

    options = stored_options(db, question.id)
    assert [option.option_text for option in options] == ["New 1", "New 2"]
    assert [option.is_correct for option in options] == [False, True]


def test_replacement_discards_the_old_options_entirely(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=4)

    call_update(
        db, actor, template, question, update_request(options=option_data(2, prefix="Fresh"))
    )

    assert option_count(db) == 2
    assert "Option 1" not in option_texts(db, question.id)


def test_replacement_accepts_the_two_option_boundary(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    call_update(db, actor, template, question, update_request(options=option_data(2)))

    assert len(stored_options(db, question.id)) == 2


def test_replacement_accepts_the_six_option_boundary(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    call_update(db, actor, template, question, update_request(options=option_data(6)))

    assert len(stored_options(db, question.id)) == 6


@pytest.mark.parametrize("count", [0, 1, 7])
def test_replacement_rejects_an_invalid_option_count(db, count):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(
            db, actor, template, question, raw_update(options=option_data(count))
        )

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_replacement_rejects_zero_correct_options(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(
            db,
            actor,
            template,
            question,
            raw_update(options=option_data(3, correct_index=-1)),
        )

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_replacement_rejects_multiple_correct_options(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = option_data(3)
    options[1]["is_correct"] = True

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


@pytest.mark.parametrize("text_value", ["", "   ", "\t\n"])
def test_replacement_rejects_blank_option_text(db, text_value):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = option_data(2)
    options[1]["option_text"] = text_value

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


@pytest.mark.parametrize("position", [0, -1])
def test_replacement_rejects_a_non_positive_option_position(db, position):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = option_data(2)
    options[1]["position"] = position

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_replacement_rejects_duplicate_option_positions(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = option_data(2)
    options[1]["position"] = options[0]["position"]

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


@pytest.mark.parametrize("value", [1, 0, "true", "false", 1.0, None])
def test_replacement_rejects_a_non_boolean_correctness_flag(db, value):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = [
        raw_option("A", 1, value),
        raw_option("B", 2, False),
    ]

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))

    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_a_string_false_flag_cannot_satisfy_the_one_correct_rule(db):
    """The specific exploit: the only "correct" option flagged with "false"."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    options = [raw_option("A", 1, "false"), raw_option("B", 2, False)]

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(options=options))


def test_omitted_options_leave_the_existing_collection_untouched(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=4)

    call_update(db, actor, template, question, update_request(score=8))

    assert option_texts(db, question.id) == [
        "Option 1",
        "Option 2",
        "Option 3",
        "Option 4",
    ]


def test_omitted_options_are_never_read_as_an_empty_replacement(db):
    """A payload that says nothing about options must not delete them."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    call_update(db, actor, template, question, update_request(question_text="Text only"))

    assert option_count(db) == 3


def test_replacement_keeps_the_question_owned_by_the_same_template(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    call_update(db, actor, template, question, update_request(options=option_data(2)))

    stored = stored_question(db, question.id)
    assert stored.exam_template_id == template.id
    assert question_count(db) == 1


def test_replacement_does_not_touch_another_questions_options(db):
    actor, template = seed(db)
    first = make_question(db, template, position=1, options_count=2)
    second = make_question(db, template, position=2, options_count=3)

    call_update(db, actor, template, first, update_request(options=option_data(2, prefix="X")))

    assert option_texts(db, second.id) == ["Option 1", "Option 2", "Option 3"]


# --- Ownership and lookup --------------------------------------------------


def test_a_question_in_the_specified_template_is_updated(db):
    actor, template = seed(db)
    question = make_question(db, template)

    call_update(db, actor, template, question, update_request(score=3))

    assert stored_question(db, question.id).score == 3


def test_a_question_from_another_template_is_rejected(db):
    actor, template = seed(db)
    other_template = make_template(db, actor.hr_user.id, name="Other")
    foreign_question = make_question(db, other_template, question_text="Foreign")

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        call_update(db, actor, template, foreign_question, update_request(score=99))

    # The foreign question is untouched, and so is its template.
    assert stored_question(db, foreign_question.id).score == 5
    assert stored_question(db, foreign_question.id).question_text == "Foreign"


def test_a_question_from_another_template_is_not_reported_as_a_conflict(db):
    """The scoped lookup must not disclose that another template holds the id."""

    actor, template = seed(db)
    other_template = make_template(db, actor.hr_user.id, name="Other")
    foreign_question = make_question(db, other_template)

    with pytest.raises(ExamTemplateQuestionNotFoundError) as excinfo:
        call_update(db, actor, template, foreign_question, update_request(score=2))

    assert not isinstance(excinfo.value, ExamTemplateQuestionPositionConflictError)


def test_a_missing_template_is_reported_as_not_found(db):
    actor, _template = seed(db)

    with pytest.raises(ExamTemplateNotFoundError):
        update_template_question(
            db,
            actor,
            exam_template_id=999,
            question_id=1,
            request=update_request(score=2),
        )


def test_a_missing_question_is_reported_as_not_found(db):
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        update_template_question(
            db,
            actor,
            exam_template_id=template.id,
            question_id=999,
            request=update_request(score=2),
        )


def test_a_missing_question_does_not_change_the_option_count(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)

    with pytest.raises(ExamTemplateQuestionNotFoundError):
        update_template_question(
            db,
            actor,
            exam_template_id=template.id,
            question_id=999,
            request=update_request(options=option_data(2)),
        )

    assert option_count(db) == 3
    assert stored_question(db, question.id).question_text == "Original question"


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_every_permitted_hr_role_can_update(db, role):
    actor, template = seed(db, role)
    question = make_question(db, template)

    call_update(db, actor, template, question, update_request(score=6))

    assert stored_question(db, question.id).score == 6


def test_an_unresolvable_role_is_denied(db):
    """A role that is not a persisted ``HRRole`` fails closed."""

    actor, template = seed(db)
    question = make_question(db, template)
    forged = replace(actor, role="HRAdmin")

    with pytest.raises(ExamTemplateAuthorizationError):
        call_update(db, forged, template, question, update_request(score=6))

    assert stored_question(db, question.id).score == 5


def test_a_missing_role_is_denied(db):
    actor, template = seed(db)
    question = make_question(db, template)
    forged = replace(actor, role=None)

    with pytest.raises(ExamTemplateAuthorizationError):
        call_update(db, forged, template, question, update_request(score=6))

    assert stored_question(db, question.id).score == 5


def test_authorization_runs_before_the_template_is_read(db):
    """An unauthorized caller must learn nothing about which templates exist."""

    actor, _template = seed(db)
    forged = replace(actor, role="TechnicalSupport")

    with pytest.raises(ExamTemplateAuthorizationError):
        update_template_question(
            db,
            forged,
            exam_template_id=999,
            question_id=999,
            request=update_request(score=6),
        )


def test_authorization_runs_before_validation(db):
    """A denied caller gets the authorization error, not a validation hint."""

    actor, template = seed(db)
    question = make_question(db, template)
    forged = replace(actor, role="TechnicalSupport")

    with pytest.raises(ExamTemplateAuthorizationError):
        call_update(db, forged, template, question, raw_update(score=0))


def test_authorization_runs_before_any_write(db):
    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    forged = replace(actor, role="TechnicalSupport")

    with pytest.raises(ExamTemplateAuthorizationError):
        call_update(
            db,
            forged,
            template,
            question,
            update_request(question_text="Denied", options=option_data(2)),
        )

    stored = stored_question(db, question.id)
    assert stored.question_text == "Original question"
    assert option_texts(db, question.id) == ["Option 1", "Option 2", "Option 3"]


def test_a_client_supplied_role_cannot_be_smuggled_through_the_payload(db):
    """The payload has no role field, and an extra one is rejected."""

    from pydantic import ValidationError

    actor, template = seed(db)
    question = make_question(db, template)

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate.model_validate(
            {"score": 5, "role": "HRManagement"}
        )

    assert stored_question(db, question.id).score == 5


# --- Question position conflicts ------------------------------------------


def test_moving_a_question_onto_a_taken_position_is_rejected(db):
    actor, template = seed(db)
    first = make_question(db, template, position=1)
    second = make_question(db, template, position=2)

    with pytest.raises(ExamTemplateQuestionPositionConflictError):
        call_update(db, actor, template, second, update_request(position=1))

    assert stored_question(db, first.id).position == 1
    assert stored_question(db, second.id).position == 2


def test_moving_a_question_to_a_free_position_succeeds(db):
    actor, template = seed(db)
    make_question(db, template, position=1)
    second = make_question(db, template, position=2)

    call_update(db, actor, template, second, update_request(position=7))

    assert stored_question(db, second.id).position == 7


def test_rewriting_a_questions_own_position_is_not_a_conflict(db):
    """The pre-check excludes the question being updated."""

    actor, template = seed(db)
    question = make_question(db, template, position=3)

    call_update(db, actor, template, question, update_request(position=3))

    assert stored_question(db, question.id).position == 3


def test_a_taken_position_rejection_leaves_the_options_untouched(db):
    actor, template = seed(db)
    make_question(db, template, position=1)
    second = make_question(db, template, position=2, options_count=3)

    with pytest.raises(ExamTemplateQuestionPositionConflictError):
        call_update(
            db,
            actor,
            template,
            second,
            update_request(position=1, options=option_data(2, prefix="Rejected")),
        )

    assert option_texts(db, second.id) == ["Option 1", "Option 2", "Option 3"]


def test_the_database_constraint_catches_a_position_race_the_precheck_missed(db):
    """Prove the constraint, not just the pre-check, produces the domain error.

    The pre-check is disabled so the write reaches the database with a position
    another question already holds. The constraint fires and the service
    translates it into the same domain error, which is the guarantee the
    pre-check alone cannot provide.
    """

    actor, template = seed(db)
    make_question(db, template, position=1)
    second = make_question(db, template, position=2)

    import app.services.exam_template_question_update as module

    original = module._position_is_taken
    module._position_is_taken = lambda *args, **kwargs: False
    try:
        with pytest.raises(ExamTemplateQuestionPositionConflictError):
            call_update(db, actor, template, second, update_request(position=1))
    finally:
        module._position_is_taken = original

    assert stored_question(db, second.id).position == 2


def test_the_question_position_violation_detector_accepts_only_its_constraint(db):
    """Constraint translation must not swallow unrelated integrity failures."""

    from sqlalchemy.exc import IntegrityError as SAIntegrityError

    position_error = SAIntegrityError(
        "stmt",
        {},
        Exception(
            "UNIQUE constraint failed: "
            "exam_template_questions.exam_template_id, "
            "exam_template_questions.position"
        ),
    )
    unrelated = SAIntegrityError(
        "stmt", {}, Exception("UNIQUE constraint failed: hr_users.username")
    )

    assert _is_question_position_violation(position_error) is True
    assert _is_question_position_violation(unrelated) is False


def test_the_option_position_violation_detector_accepts_only_its_constraint(db):
    from sqlalchemy.exc import IntegrityError as SAIntegrityError

    option_error = SAIntegrityError(
        "stmt",
        {},
        Exception(
            "UNIQUE constraint failed: "
            "exam_template_question_options.exam_template_question_id, "
            "exam_template_question_options.position"
        ),
    )
    unrelated = SAIntegrityError(
        "stmt", {}, Exception("UNIQUE constraint failed: hr_users.username")
    )

    assert _is_option_position_violation(option_error) is True
    assert _is_option_position_violation(unrelated) is False


# --- Database and transaction safety --------------------------------------


def test_a_failure_during_option_replacement_leaves_no_partial_state(db):
    """A failure after the clear phase must not leave the options deleted.

    The second phase is forced to fail after the first phase has already
    emitted its DELETEs, which is exactly the window a naive implementation
    would leak. The rollback must restore the original collection.
    """

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    original_texts = option_texts(db, question.id)

    import app.services.exam_template_question_update as module

    original_flush = Session.flush
    calls = {"count": 0}

    def failing_flush(self, *args, **kwargs):
        calls["count"] += 1
        # The first flush inside ``_replace_options`` is the clear phase; fail
        # on the second so the deletes have already been issued.
        if calls["count"] == 2:
            raise SQLAlchemyError("simulated failure after the clear phase")
        return original_flush(self, *args, **kwargs)

    Session.flush = failing_flush
    try:
        with pytest.raises(SQLAlchemyError):
            call_update(
                db, actor, template, question, update_request(options=option_data(2))
            )
    finally:
        Session.flush = original_flush

    assert option_texts(db, question.id) == original_texts
    assert len(original_texts) == 3


def test_a_database_failure_rolls_back_and_propagates_the_original_error(db):
    actor, template = seed(db)
    question = make_question(db, template, score=5)

    rollbacks = {"count": 0}
    original_rollback = db.rollback

    def counting_rollback():
        rollbacks["count"] += 1
        return original_rollback()

    db.rollback = counting_rollback

    import app.services.exam_template_question_update as module

    original_flush = Session.flush

    def failing_flush(self, *args, **kwargs):
        raise SQLAlchemyError("simulated database failure")

    Session.flush = failing_flush
    try:
        with pytest.raises(SQLAlchemyError) as excinfo:
            call_update(db, actor, template, question, update_request(score=9))
    finally:
        Session.flush = original_flush

    assert rollbacks["count"] == 1
    # The original exception is re-raised unchanged, not converted.
    assert type(excinfo.value) is SQLAlchemyError
    assert not isinstance(excinfo.value, ExamTemplateQuestionUpdateError)


def test_a_database_failure_is_not_converted_into_a_domain_error(db):
    actor, template = seed(db)
    question = make_question(db, template)

    import app.services.exam_template_question_update as module

    original_flush = Session.flush

    def failing_flush(self, *args, **kwargs):
        raise SQLAlchemyError("simulated database failure")

    Session.flush = failing_flush
    try:
        with pytest.raises(SQLAlchemyError) as excinfo:
            call_update(db, actor, template, question, update_request(score=9))
    finally:
        Session.flush = original_flush

    assert not isinstance(
        excinfo.value,
        (
            ExamTemplateQuestionValidationError,
            ExamTemplateQuestionNotFoundError,
            ExamTemplateQuestionPositionConflictError,
            ExamTemplateQuestionOptionPositionConflictError,
        ),
    )


def test_an_unrelated_integrity_failure_is_re_raised_unchanged(db):
    """Only the two understood constraints are translated."""

    actor, template = seed(db)
    question = make_question(db, template)

    import app.services.exam_template_question_update as module

    original_flush = Session.flush
    unrelated = IntegrityError(
        "stmt", {}, Exception("UNIQUE constraint failed: hr_users.username")
    )

    def failing_flush(self, *args, **kwargs):
        raise unrelated

    Session.flush = failing_flush
    try:
        with pytest.raises(IntegrityError) as excinfo:
            call_update(db, actor, template, question, update_request(score=9))
    finally:
        Session.flush = original_flush

    assert excinfo.value is unrelated


def test_domain_errors_are_not_caught_as_database_failures(db):
    """A validation failure must not be turned into a 500-shaped error."""

    actor, template = seed(db)
    question = make_question(db, template)

    with pytest.raises(ExamTemplateQuestionValidationError):
        call_update(db, actor, template, question, raw_update(score=0))


def test_the_service_never_commits(db):
    """The caller owns the transaction; the service only flushes."""

    actor, template = seed(db)
    question = make_question(db, template)

    commits = {"count": 0}
    original_commit = db.commit

    def counting_commit():
        commits["count"] += 1
        return original_commit()

    db.commit = counting_commit

    call_update(db, actor, template, question, update_request(score=8))

    assert commits["count"] == 0
    # The change is flushed but not committed, so it is visible in this session.
    assert stored_question(db, question.id).score == 8


def test_an_uncommitted_update_is_discarded_by_rollback(db):
    """Proves the write really is still inside the caller's transaction."""

    actor, template = seed(db)
    question = make_question(db, template, score=5)

    call_update(db, actor, template, question, update_request(score=8))
    db.rollback()

    assert stored_question(db, question.id).score == 5


def test_a_committed_update_survives(db):
    actor, template = seed(db)
    question = make_question(db, template, score=5)

    call_update(db, actor, template, question, update_request(score=8))
    db.commit()

    assert stored_question(db, question.id).score == 8


# --- Snapshot immutability -------------------------------------------------


def exam_window() -> tuple[datetime, datetime]:
    now = datetime.now(timezone.utc)
    return now, now + timedelta(days=7)


def make_exam_from_template(db: Session, template: ExamTemplate, creator_id: int, name: str) -> Exam:
    available_from, available_until = exam_window()
    return create_exam_from_template(
        db,
        name=name,
        duration_minutes=25,
        available_from=available_from,
        available_until=available_until,
        created_by_hr_user_id=creator_id,
        template=template,
    )


def exam_snapshot(db: Session, exam_id: int):
    """Read the exam-owned content as plain tuples so nothing is lazily merged."""

    db.expire_all()
    questions = list(
        db.scalars(
            select(ExamQuestion)
            .where(ExamQuestion.exam_id == exam_id)
            .order_by(ExamQuestion.id)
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
                question.id,
                question.text,
                question.score,
                question.image_reference,
                tuple(
                    (option.id, option.text, option.position, option.is_correct)
                    for option in options
                ),
            )
        )
    return snapshot


def test_editing_a_template_question_leaves_an_existing_exam_unchanged(db):
    """The core FR-01 boundary: template edits are not exam edits."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    db.commit()

    exam = make_exam_from_template(db, template, actor.hr_user.id, "Exam A")
    db.commit()
    before = exam_snapshot(db, exam.id)
    assert len(before) == 1

    call_update(
        db,
        actor,
        template,
        question,
        update_request(
            question_text="Edited template text",
            score=42,
            image_reference="edited.png",
            options=option_data(2, correct_index=1, prefix="Edited"),
        ),
    )
    db.commit()

    # The template reflects the new values.
    stored = stored_question(db, question.id)
    assert stored.question_text == "Edited template text"
    assert stored.score == 42
    assert stored.image_reference == "edited.png"
    assert [option.option_text for option in stored_options(db, question.id)] == [
        "Edited 1",
        "Edited 2",
    ]

    # The exam snapshot is byte-for-byte what it was.
    assert exam_snapshot(db, exam.id) == before


def test_existing_exam_option_correctness_survives_a_template_edit(db):
    """The answer key of a created exam must not move when the template changes."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    db.commit()

    exam = make_exam_from_template(db, template, actor.hr_user.id, "Exam B")
    db.commit()

    db.expire_all()
    exam_question = db.scalars(
        select(ExamQuestion).where(ExamQuestion.exam_id == exam.id)
    ).one()
    before_correct = [
        (option.text, option.is_correct)
        for option in db.scalars(
            select(ExamQuestionOption)
            .where(ExamQuestionOption.exam_question_id == exam_question.id)
            .order_by(ExamQuestionOption.position)
        )
    ]
    assert before_correct == [("Option 1", True), ("Option 2", False), ("Option 3", False)]

    # Move the correct answer to a different option in the template.
    call_update(
        db,
        actor,
        template,
        question,
        update_request(options=option_data(3, correct_index=2, prefix="Moved")),
    )
    db.commit()

    db.expire_all()
    after_correct = [
        (option.text, option.is_correct)
        for option in db.scalars(
            select(ExamQuestionOption)
            .where(ExamQuestionOption.exam_question_id == exam_question.id)
            .order_by(ExamQuestionOption.position)
        )
    ]
    assert after_correct == before_correct


def test_a_new_exam_receives_the_updated_template_content(db):
    """Future exams must pick up the edit, which is the point of a template."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    db.commit()

    make_exam_from_template(db, template, actor.hr_user.id, "Exam Before")
    db.commit()

    call_update(
        db,
        actor,
        template,
        question,
        update_request(
            question_text="Updated for future exams",
            score=15,
            options=option_data(2, correct_index=1, prefix="Future"),
        ),
    )
    db.commit()

    later = make_exam_from_template(db, template, actor.hr_user.id, "Exam After")
    db.commit()

    snapshot = exam_snapshot(db, later.id)
    assert len(snapshot) == 1
    _id, text, score, _image, options = snapshot[0]
    assert text == "Updated for future exams"
    assert score == 15
    assert [option[1] for option in options] == ["Future 1", "Future 2"]
    assert [option[3] for option in options] == [False, True]


def test_the_service_writes_no_exam_owned_rows(db):
    """Editing a template must not create or modify exam content."""

    actor, template = seed(db)
    question = make_question(db, template, options_count=3)
    db.commit()

    exam = make_exam_from_template(db, template, actor.hr_user.id, "Exam C")
    db.commit()

    db.expire_all()
    exam_questions_before = len(list(db.scalars(select(ExamQuestion))))
    exam_options_before = len(list(db.scalars(select(ExamQuestionOption))))

    call_update(
        db,
        actor,
        template,
        question,
        update_request(question_text="No propagation", options=option_data(5)),
    )
    db.commit()

    db.expire_all()
    assert len(list(db.scalars(select(ExamQuestion)))) == exam_questions_before
    assert len(list(db.scalars(select(ExamQuestionOption)))) == exam_options_before


def test_a_template_question_has_no_exam_foreign_key(db):
    """Immutability is structural: there is no link to propagate through."""

    columns = {column.name for column in ExamTemplateQuestion.__table__.columns}

    assert "exam_id" not in columns
    assert "exam_question_id" not in columns
    assert "exam_template_id" in columns


# --- Error hierarchy -------------------------------------------------------


def test_every_service_error_shares_one_base_class(db):
    for error in (
        ExamTemplateQuestionNotFoundError,
        ExamTemplateQuestionOptionPositionConflictError,
    ):
        assert issubclass(error, ExamTemplateQuestionUpdateError)


def test_the_update_errors_are_distinct_from_the_creation_errors(db):
    """A caller can tell an update failure from a creation failure."""

    assert not issubclass(ExamTemplateQuestionNotFoundError, ExamTemplateQuestionValidationError)
    assert not issubclass(
        ExamTemplateQuestionOptionPositionConflictError,
        ExamTemplateQuestionPositionConflictError,
    )


def test_error_messages_carry_no_database_detail(db):
    actor, template = seed(db)
    question = make_question(db, template)
    make_question(db, template, position=2)

    with pytest.raises(ExamTemplateQuestionPositionConflictError) as excinfo:
        call_update(db, actor, template, question, update_request(position=2))

    message = str(excinfo.value)
    assert "INSERT" not in message
    assert "UPDATE" not in message
    assert "SELECT" not in message
    assert "Traceback" not in message
