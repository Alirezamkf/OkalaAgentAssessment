"""Service tests for the Issue #68 template question creation.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from explicit
DDL that mirrors the ORM constraints, foreign keys are enforced, and the ORM
models are used for every read and write. Nothing about persistence, the option
rules, or the rollback behaviour is simulated.

The governing rules are FR-02 (page 6): a question has 2 to 6 text options,
exactly one correct option, a positive integer score, mandatory question text,
and an optional image. The service enforces them independently of the Issue #67
schemas, so several tests build payloads with ``model_construct`` to bypass
schema validation and prove the service refuses them on its own.

Scope boundaries asserted here: a template question belongs to exactly one
template, no exam foreign key is written, no global question-bank row appears,
and the service never commits.
"""

import os
from dataclasses import replace

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError, OperationalError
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
from app.models.hr_user_role import HRUserRole  # noqa: E402
from app.schemas.exam_template_question import (  # noqa: E402
    ExamTemplateQuestionCreate,
    TemplateQuestionOptionCreate,
)
from app.services.exam_template_question_creation import (  # noqa: E402
    ExamTemplateAuthorizationError,
    ExamTemplateNotFoundError,
    ExamTemplateQuestionError,
    ExamTemplateQuestionPositionConflictError,
    ExamTemplateQuestionValidationError,
    create_template_question,
    require_template_management_access,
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


def make_hr(db: Session, username: str, role: HRRole, *, hr_user_id: int | None = None) -> HRUser:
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


def make_actor(db: Session, role: HRRole = HRRole.HR, username: str = "actor") -> AuthenticatedHR:
    """Build the authenticated identity the session dependency would produce."""

    user = make_hr(db, username, role)
    return AuthenticatedHR(hr_user=user, role=role, session=None)


def make_template(db: Session, creator_id: int, *, name: str = "Template") -> ExamTemplate:
    template = ExamTemplate(name=name, created_by_hr_user_id=creator_id)
    db.add(template)
    db.commit()
    return template


def options(count: int, *, correct_index: int = 0) -> list[dict]:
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
        "options": options(4),
    }
    data.update(overrides)
    return data


def request_of(**overrides) -> ExamTemplateQuestionCreate:
    return ExamTemplateQuestionCreate.model_validate(payload(**overrides))


def raw_request(**overrides) -> ExamTemplateQuestionCreate:
    """Build a payload that bypasses schema validation.

    The service must not rely on its caller having validated anything, so the
    validation tests construct the object directly.
    """

    return ExamTemplateQuestionCreate.model_construct(
        question_text=overrides.get("question_text", "Question"),
        score=overrides.get("score", 5),
        image_reference=overrides.get("image_reference"),
        position=overrides.get("position", 1),
        options=overrides.get("options", []),
    )


def raw_option(text_value: str, position: int, is_correct: bool):
    return TemplateQuestionOptionCreate.model_construct(
        option_text=text_value, position=position, is_correct=is_correct
    )


def question_count(db: Session) -> int:
    return len(list(db.scalars(select(ExamTemplateQuestion))))


def option_count(db: Session) -> int:
    return len(list(db.scalars(select(ExamTemplateQuestionOption))))


def stored_questions(db: Session) -> list[ExamTemplateQuestion]:
    db.expire_all()
    return list(db.scalars(select(ExamTemplateQuestion).order_by(ExamTemplateQuestion.id)))


def stored_options(db: Session) -> list[ExamTemplateQuestionOption]:
    db.expire_all()
    return list(
        db.scalars(
            select(ExamTemplateQuestionOption).order_by(
                ExamTemplateQuestionOption.position
            )
        )
    )


def seed(db: Session, role: HRRole = HRRole.HR) -> tuple[AuthenticatedHR, ExamTemplate]:
    actor = make_actor(db, role)
    template = make_template(db, actor.hr_user.id)
    return actor, template


# --- Successful creation ---------------------------------------------------


def test_creates_a_question_with_its_options(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    assert question.id is not None
    assert question.exam_template_id == template.id
    assert question.question_text == "What is the capital of France?"
    assert question.score == 5
    assert question.position == 1
    assert len(question.options) == 4
    assert question_count(db) == 1
    assert option_count(db) == 4


def test_creates_a_question_with_exactly_two_options(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(options=options(2)),
    )

    assert len(question.options) == 2
    assert option_count(db) == 2
    assert sum(1 for option in stored_options(db) if option.is_correct) == 1


def test_creates_a_question_with_exactly_six_options(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(options=options(6, correct_index=5)),
    )

    assert len(question.options) == 6
    assert option_count(db) == 6
    correct = [option for option in stored_options(db) if option.is_correct]
    assert len(correct) == 1
    assert correct[0].position == 6


def test_question_and_options_are_associated_with_the_intended_template(db) -> None:
    actor = make_actor(db)
    target = make_template(db, actor.hr_user.id, name="Target")
    other = make_template(db, actor.hr_user.id, name="Other")

    question = create_template_question(
        db, actor, exam_template_id=target.id, request=request_of()
    )

    assert question.exam_template_id == target.id
    persisted = stored_questions(db)
    assert len(persisted) == 1
    assert persisted[0].exam_template_id == target.id
    assert persisted[0].exam_template_id != other.id
    # Every option hangs off that one question, and the other template is empty.
    assert {option.exam_template_question_id for option in stored_options(db)} == {
        persisted[0].id
    }
    assert db.scalars(
        select(ExamTemplateQuestion).where(ExamTemplateQuestion.exam_template_id == other.id)
    ).first() is None


def test_question_text_and_option_text_are_trimmed(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(
            question_text="  Padded question  ",
            options=[
                {"option_text": "  A  ", "position": 1, "is_correct": True},
                {"option_text": "  B  ", "position": 2, "is_correct": False},
            ],
        ),
    )

    assert question.question_text == "Padded question"
    assert [option.option_text for option in stored_options(db)] == ["A", "B"]


def test_image_reference_is_stored_when_supplied(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(image_reference="opaque-storage-id-123"),
    )

    assert question.image_reference == "opaque-storage-id-123"
    assert stored_questions(db)[0].image_reference == "opaque-storage-id-123"


def test_image_reference_is_optional(db) -> None:
    actor, template = seed(db)

    question = create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    assert question.image_reference is None


def test_options_are_persisted_in_position_order(db) -> None:
    actor, template = seed(db)

    create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(
            options=[
                {"option_text": "Third", "position": 3, "is_correct": False},
                {"option_text": "First", "position": 1, "is_correct": True},
                {"option_text": "Second", "position": 2, "is_correct": False},
            ]
        ),
    )

    assert [option.position for option in stored_options(db)] == [1, 2, 3]
    assert [option.option_text for option in stored_options(db)] == [
        "First",
        "Second",
        "Third",
    ]


def test_different_positions_are_allowed_in_the_same_template(db) -> None:
    actor, template = seed(db)

    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of(position=1)
    )
    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of(position=2)
    )

    assert question_count(db) == 2
    assert [question.position for question in stored_questions(db)] == [1, 2]


def test_the_same_position_is_allowed_in_a_different_template(db) -> None:
    actor = make_actor(db)
    first = make_template(db, actor.hr_user.id, name="First")
    second = make_template(db, actor.hr_user.id, name="Second")

    create_template_question(
        db, actor, exam_template_id=first.id, request=request_of(position=1)
    )
    create_template_question(
        db, actor, exam_template_id=second.id, request=request_of(position=1)
    )

    assert question_count(db) == 2


# --- Scope boundaries ------------------------------------------------------


def test_no_exam_foreign_key_is_written(db) -> None:
    """A template question belongs to a template, never to an exam."""

    actor, template = seed(db)

    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    columns = {
        row[1]
        for row in db.execute(
            text("PRAGMA table_info(exam_template_questions)")
        ).all()
    }
    assert "exam_template_id" in columns
    assert not any("exam" in column and column != "exam_template_id" for column in columns)


def test_no_global_question_bank_record_is_created(db) -> None:
    """The only rows written are the template question and its options."""

    actor, template = seed(db)

    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    tables = {
        row[0]
        for row in db.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }
    # ``sqlite_sequence`` is SQLite's own bookkeeping for AUTOINCREMENT, not a
    # table this codebase creates.
    tables.discard("sqlite_sequence")
    assert tables == {
        "hr_users",
        "hr_user_roles",
        "exam_templates",
        "exam_template_questions",
        "exam_template_question_options",
    }
    # Exactly one question row, owned by the template, and nothing else.
    assert question_count(db) == 1
    assert stored_questions(db)[0].exam_template_id == template.id


def test_the_service_does_not_commit(db) -> None:
    """The caller owns the transaction, so a rollback must discard everything."""

    actor, template = seed(db)

    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    # The rows exist in the open transaction.
    assert question_count(db) == 1
    db.rollback()
    # And are gone once it is discarded, which proves no commit happened.
    assert question_count(db) == 0
    assert option_count(db) == 0


# --- Validation ------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 7, 8])
def test_option_count_outside_the_prd_range_is_rejected(db, count: int) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(options=[raw_option(f"O{i}", i + 1, i == 0) for i in range(count)]),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_zero_correct_options_is_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, False), raw_option("B", 2, False)]
            ),
        )

    assert question_count(db) == 0


def test_multiple_correct_options_is_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, True), raw_option("B", 2, True)]
            ),
        )

    assert question_count(db) == 0


@pytest.mark.parametrize("blank", ["", "   ", "\t", "\n  "])
def test_blank_option_text_is_rejected(db, blank: str) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option(blank, 1, True), raw_option("B", 2, False)]
            ),
        )

    assert question_count(db) == 0


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_question_text_is_rejected(db, blank: str) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                question_text=blank,
                options=[raw_option("A", 1, True), raw_option("B", 2, False)],
            ),
        )

    assert question_count(db) == 0


@pytest.mark.parametrize("score", [0, -1, -100])
def test_non_positive_score_is_rejected(db, score: int) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                score=score,
                options=[raw_option("A", 1, True), raw_option("B", 2, False)],
            ),
        )

    assert question_count(db) == 0


@pytest.mark.parametrize("position", [0, -1])
def test_non_positive_position_is_rejected(db, position: int) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                position=position,
                options=[raw_option("A", 1, True), raw_option("B", 2, False)],
            ),
        )

    assert question_count(db) == 0


def test_duplicate_option_positions_are_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, True), raw_option("B", 1, False)]
            ),
        )

    assert question_count(db) == 0


def test_blank_image_reference_is_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                image_reference="   ",
                options=[raw_option("A", 1, True), raw_option("B", 2, False)],
            ),
        )

    assert question_count(db) == 0


# --- Option correctness flag typing ---------------------------------------
#
# ``is_correct`` must be a real Boolean. These payloads bypass the Issue #67
# schema with ``model_construct``, so they reach the service exactly as written
# and prove it validates the flag independently of Pydantic.


@pytest.mark.parametrize(
    "value",
    [1, 0, "true", "false", "True", "False", 1.0, 0.0, None, [], {}, object()],
)
def test_non_boolean_correctness_flag_is_rejected(db, value) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[
                    raw_option("A", 1, value),
                    raw_option("B", 2, False),
                ]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_integer_one_as_correctness_flag_is_rejected(db) -> None:
    """``1`` is truthy, so without the type check it would pass as correct."""

    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, 1), raw_option("B", 2, False)]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_integer_zero_as_correctness_flag_is_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, True), raw_option("B", 2, 0)]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_string_true_as_correctness_flag_is_rejected(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, "true"), raw_option("B", 2, False)]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_string_false_as_correctness_flag_is_rejected(db) -> None:
    """``"false"`` is a non-empty string, so it is truthy and would count as correct."""

    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, True), raw_option("B", 2, "false")]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_string_false_alone_would_otherwise_satisfy_the_one_correct_rule(db) -> None:
    """The gap this hardening closes, stated directly.

    A payload whose only "correct" option carries the string ``"false"`` is
    truthy, so a truthiness-based count sees exactly one correct option and
    accepts it. The type check must reject it instead.
    """

    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(
                options=[raw_option("A", 1, "false"), raw_option("B", 2, False)]
            ),
        )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_real_booleans_are_still_accepted(db) -> None:
    """The strict check must not break the ordinary case."""

    actor, template = seed(db)

    question = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=raw_request(
            options=[
                raw_option("A", 1, False),
                raw_option("B", 2, True),
                raw_option("C", 3, False),
            ]
        ),
    )

    assert question.id is not None
    assert question_count(db) == 1
    assert option_count(db) == 3
    correct = [option for option in stored_options(db) if option.is_correct]
    assert len(correct) == 1
    assert correct[0].option_text == "B"


def test_the_schema_also_rejects_a_non_boolean_correctness_flag() -> None:
    """Pydantic is the first gate; the service check is the second."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate.model_validate(
            payload(
                options=[
                    {"option_text": "A", "position": 1, "is_correct": "false"},
                    {"option_text": "B", "position": 2, "is_correct": False},
                ]
            )
        )


def test_the_schema_rejects_an_invalid_option_collection_before_the_service() -> None:
    """The Issue #67 schema is the first gate, and it rejects the same rules."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate.model_validate(payload(options=options(1)))

    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate.model_validate(payload(options=options(7)))

    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate.model_validate(
            payload(score=0)
        )


# --- Duplicate position ----------------------------------------------------


def test_duplicate_question_position_in_the_same_template_is_rejected(db) -> None:
    actor, template = seed(db)
    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of(position=1)
    )

    with pytest.raises(ExamTemplateQuestionPositionConflictError):
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of(position=1)
        )

    # The first question is untouched and no second one was added.
    assert question_count(db) == 1
    assert option_count(db) == 4


def test_duplicate_position_does_not_modify_the_existing_question(db) -> None:
    actor, template = seed(db)
    original = create_template_question(
        db,
        actor,
        exam_template_id=template.id,
        request=request_of(position=1, question_text="Original"),
    )

    with pytest.raises(ExamTemplateQuestionPositionConflictError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=request_of(position=1, question_text="Replacement"),
        )

    persisted = stored_questions(db)
    assert len(persisted) == 1
    assert persisted[0].id == original.id
    assert persisted[0].question_text == "Original"


def test_concurrent_position_insert_is_translated_to_the_conflict_error(db, monkeypatch) -> None:
    """The unique constraint, not the pre-check, is the real guarantee.

    The pre-check is stubbed to report the position as free, which is what a
    concurrent insert that slips past the read would look like. The flush then
    hits the unique constraint, and that must surface as the same domain error
    rather than an integrity failure.
    """

    actor, template = seed(db)
    create_template_question(
        db, actor, exam_template_id=template.id, request=request_of(position=1)
    )
    # The service does not commit, so the first question lives in the open
    # transaction. Committing here makes it real, the way a route would have,
    # so the second call is a genuine duplicate rather than a same-transaction
    # artefact.
    db.commit()

    import app.services.exam_template_question_creation as module

    monkeypatch.setattr(module, "_position_is_taken", lambda *_args: False)

    with pytest.raises(ExamTemplateQuestionPositionConflictError):
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of(position=1)
        )

    assert question_count(db) == 1


# --- Authorization ---------------------------------------------------------


@pytest.mark.parametrize(
    "role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT]
)
def test_every_persisted_hr_role_may_create_a_template_question(db, role: HRRole) -> None:
    actor, template = seed(db, role)

    question = create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    assert question.id is not None
    assert question_count(db) == 1


def test_an_actor_without_a_usable_role_is_refused(db) -> None:
    actor, template = seed(db)
    # ``AuthenticatedHR`` is frozen, so a forged identity is built explicitly
    # rather than mutated. A client-supplied role string is not an ``HRRole``.
    forged = replace(actor, role="HR")

    with pytest.raises(ExamTemplateAuthorizationError):
        create_template_question(
            db, forged, exam_template_id=template.id, request=request_of()
        )

    assert question_count(db) == 0


def test_an_actor_with_no_role_is_refused(db) -> None:
    actor, template = seed(db)
    forged = replace(actor, role=None)

    with pytest.raises(ExamTemplateAuthorizationError):
        create_template_question(
            db, forged, exam_template_id=template.id, request=request_of()
        )

    assert question_count(db) == 0


def test_an_actor_with_an_unknown_role_value_is_refused(db) -> None:
    actor, template = seed(db)
    forged = replace(actor, role=object())

    with pytest.raises(ExamTemplateAuthorizationError):
        create_template_question(
            db, forged, exam_template_id=template.id, request=request_of()
        )

    assert question_count(db) == 0


def test_authorization_runs_before_the_template_lookup(db) -> None:
    """An unauthorized caller must not learn whether a template id exists."""

    actor, _ = seed(db)
    forged = replace(actor, role=None)

    with pytest.raises(ExamTemplateAuthorizationError):
        create_template_question(
            db, forged, exam_template_id=999999, request=request_of()
        )


def test_require_template_management_access_returns_the_role(db) -> None:
    actor = make_actor(db, HRRole.HR_ADMIN)

    assert require_template_management_access(actor) is HRRole.HR_ADMIN


# --- Nonexistent template --------------------------------------------------


def test_unknown_template_is_rejected(db) -> None:
    actor, _ = seed(db)

    with pytest.raises(ExamTemplateNotFoundError):
        create_template_question(
            db, actor, exam_template_id=999999, request=request_of()
        )

    assert question_count(db) == 0


def test_unknown_template_error_is_a_domain_error(db) -> None:
    actor, _ = seed(db)

    with pytest.raises(ExamTemplateQuestionError):
        create_template_question(
            db, actor, exam_template_id=999999, request=request_of()
        )


# --- Atomicity and rollback ------------------------------------------------


def test_option_persistence_failure_rolls_back_the_question(db, monkeypatch) -> None:
    """A failure while writing options must not leave the question behind."""

    actor, template = seed(db)

    real_flush = db.flush
    calls: list[int] = []

    def failing_flush(*args, **kwargs):
        calls.append(1)
        raise OperationalError("INSERT INTO exam_template_question_options", {}, Exception("disk full"))

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(OperationalError):
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of()
        )

    assert calls, "the flush must have been attempted"
    monkeypatch.setattr(db, "flush", real_flush)
    # Nothing survived the failed unit of work.
    assert question_count(db) == 0
    assert option_count(db) == 0


def test_database_failure_during_template_lookup_rolls_back_and_propagates(db, monkeypatch) -> None:
    actor, template = seed(db)

    def failing_get(*_args, **_kwargs):
        raise OperationalError("SELECT exam_templates", {}, Exception("connection lost"))

    monkeypatch.setattr(db, "get", failing_get)

    with pytest.raises(OperationalError):
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of()
        )

    assert question_count(db) == 0


def test_database_failure_is_not_converted_into_a_domain_error(db, monkeypatch) -> None:
    actor, template = seed(db)

    def failing_flush(*_args, **_kwargs):
        raise OperationalError("INSERT", {}, Exception("boom"))

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(OperationalError) as raised:
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of()
        )

    assert not isinstance(raised.value, ExamTemplateQuestionError)


def test_rollback_is_called_on_database_failure(db, monkeypatch) -> None:
    actor, template = seed(db)
    rollbacks: list[int] = []

    def failing_flush(*_args, **_kwargs):
        raise OperationalError("INSERT", {}, Exception("boom"))

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(db, "flush", failing_flush)
    monkeypatch.setattr(db, "rollback", record_rollback)

    with pytest.raises(OperationalError):
        create_template_question(
            db, actor, exam_template_id=template.id, request=request_of()
        )

    assert rollbacks, "a database failure must roll the session back"


def test_domain_errors_are_not_caught_as_database_failures(db, monkeypatch) -> None:
    """A validation failure must not trigger the database-failure path."""

    actor, template = seed(db)
    rollbacks: list[int] = []

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(db, "rollback", record_rollback)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(options=[raw_option("A", 1, True)]),
        )

    # Validation happens before the database is touched, so no rollback is owed.
    assert not rollbacks


def test_a_rejected_request_leaves_no_partial_state(db) -> None:
    actor, template = seed(db)

    for bad in (
        raw_request(options=[raw_option("A", 1, True)]),
        raw_request(options=[raw_option("A", 1, True), raw_option("B", 2, True)]),
        raw_request(score=0, options=[raw_option("A", 1, True), raw_option("B", 2, False)]),
    ):
        with pytest.raises(ExamTemplateQuestionValidationError):
            create_template_question(
                db, actor, exam_template_id=template.id, request=bad
            )

    assert question_count(db) == 0
    assert option_count(db) == 0


def test_a_successful_creation_after_a_rejection_still_works(db) -> None:
    actor, template = seed(db)

    with pytest.raises(ExamTemplateQuestionValidationError):
        create_template_question(
            db,
            actor,
            exam_template_id=template.id,
            request=raw_request(options=[raw_option("A", 1, True)]),
        )

    question = create_template_question(
        db, actor, exam_template_id=template.id, request=request_of()
    )

    assert question.id is not None
    assert question_count(db) == 1
    assert option_count(db) == 4
