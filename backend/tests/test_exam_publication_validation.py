"""Issue #75: exam publication validation service tests.

These tests exercise ``app.services.exam_publication_validation`` against a real
SQLite database built from explicit DDL.

Why the DDL is written by hand
------------------------------
``Base.metadata.create_all()`` must not be used here. The production schema
enforces "at most one correct option per question" with a **partial** unique
index::

    CREATE UNIQUE INDEX uq_exam_question_options_one_correct
        ON exam_question_options (exam_question_id)
        WHERE is_correct = true

SQLite has no partial index support in this SQLAlchemy build, so that index
compiles without its ``WHERE`` clause and becomes a full unique index on
``exam_question_id``. That would reject *every* question's second option and
make the whole suite meaningless. The DDL below therefore mirrors the existing
snapshot tests (``test_exam_template_copy.py``, ``test_exam_template_question_
deletion.py``, ``test_exam_template_question_update.py``) and omits that index.

A consequence worth stating plainly: because the DDL also omits the
``CHECK(score > 0)`` and ``CHECK(duration_minutes BETWEEN 20 AND 25)``
constraints, a zero score or an out-of-range duration is *insertable* here. The
tests that assert those are rejected are therefore proving the **service's**
rules, not the database's. That is exactly the intent: the service must not rely
on the database to catch them, because SQLite deployments and detached objects
do not.
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus
from app.models.exam_template_question import ExamTemplateQuestion
from app.services.exam_publication_validation import (
    ExamPublicationNotFoundError,
    ExamPublicationValidation,
    ExamPublicationViolationCode,
    validate_exam_for_publication,
)

SERVICE_MODULE = (
    Path(__file__).resolve().parents[1]
    / "app"
    / "services"
    / "exam_publication_validation.py"
)

AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

SCHEMA_DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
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
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id))",
)


@pytest.fixture
def db():
    """Yield a session over an in-memory SQLite database with explicit DDL."""

    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        for statement in SCHEMA_DDL:
            connection.exec_driver_sql(statement)
        connection.exec_driver_sql(
            "INSERT INTO users (id, username, password_hash, first_name, "
            "last_name, position) VALUES (1, 'hr1', 'hash', 'A', 'B', 'Recruiter')"
        )

    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def make_exam(
    db: Session,
    *,
    name: str = "Publish Exam",
    duration_minutes: int = 25,
    available_from: datetime = AVAILABLE_FROM,
    available_until: datetime = AVAILABLE_UNTIL,
    status: ExamStatus = ExamStatus.CREATED,
    exam_template_id: int | None = None,
    use_template: bool = True,
) -> Exam:
    """Persist one exam with the supplied configuration."""

    if exam_template_id is None and use_template:
        exam_template_id = make_template(db)

    exam = Exam(
        name=name,
        duration_minutes=duration_minutes,
        available_from=available_from,
        available_until=available_until,
        created_by_hr_user_id=1,
        status=status,
        exam_template_id=exam_template_id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_question(
    db: Session,
    exam: Exam,
    *,
    text_value: str = "What is 2 + 2?",
    score: int = 1,
    options: list[tuple[str, bool]] | None = None,
) -> ExamTemplateQuestion:
    """Persist one source-template question with its options.

    ``options`` is a list of ``(text, is_correct)`` pairs. The default is a valid
    two-option single-answer question.
    """

    if options is None:
        options = [("4", True), ("5", False)]

    if exam.exam_template_id is None:
        raise ValueError("Exam must have a template before adding template questions")

    question_id = make_template_question(
        db,
        exam.exam_template_id,
        question_text=text_value,
        score=score,
        options=options,
    )
    return db.scalars(
        select(ExamTemplateQuestion).where(ExamTemplateQuestion.id == question_id)
    ).one()


def make_template(db: Session, *, name: str = "Template") -> int:
    """Persist one exam template and return its id."""

    db.execute(
        text(
            "INSERT INTO exam_templates (name, description, created_by_hr_user_id) "
            "VALUES (:name, NULL, 1)"
        ),
        {"name": name},
    )
    db.flush()
    return db.execute(text("SELECT last_insert_rowid()")).scalar_one()


def make_template_question(
    db: Session,
    template_id: int,
    *,
    question_text: str = "Template question",
    position: int | None = None,
    score: int = 1,
    options: list[tuple[str, bool]] | None = None,
) -> int:
    """Persist one template question with options and return its id."""

    if options is None:
        options = [("A", True), ("B", False)]

    if position is None:
        position = db.execute(
            text(
                "SELECT COALESCE(MAX(position), 0) + 1 "
                "FROM exam_template_questions WHERE exam_template_id = :template_id"
            ),
            {"template_id": template_id},
        ).scalar_one()

    db.execute(
        text(
            "INSERT INTO exam_template_questions "
            "(exam_template_id, question_text, position, score) "
            "VALUES (:template_id, :question_text, :position, :score)"
        ),
        {
            "template_id": template_id,
            "question_text": question_text,
            "position": position,
            "score": score,
        },
    )
    question_id = db.execute(text("SELECT last_insert_rowid()")).scalar_one()

    for option_position, (option_text, is_correct) in enumerate(options, start=1):
        db.execute(
            text(
                "INSERT INTO exam_template_question_options "
                "(exam_template_question_id, option_text, position, is_correct) "
                "VALUES (:question_id, :option_text, :position, :is_correct)"
            ),
            {
                "question_id": question_id,
                "option_text": option_text,
                "position": option_position,
                "is_correct": 1 if is_correct else 0,
            },
        )
    db.flush()
    return question_id


def codes(result: ExamPublicationValidation) -> list[str]:
    """Return the violation codes in report order."""

    return [violation.code.value for violation in result.violations]


def codes_for_question(result: ExamPublicationValidation, question_id: int) -> list[str]:
    """Return the violation codes reported against one question."""

    return [
        violation.code.value
        for violation in result.violations
        if violation.question_id == question_id
    ]


def exam_snapshot(db: Session, exam_id: int) -> tuple:
    """Capture the exam and its source content for read-only assertions."""

    exam_row = db.execute(
        text(
            "SELECT id, name, exam_template_id, status, duration_minutes, "
            "available_from, available_until, created_by_hr_user_id "
            "FROM exams WHERE id = :id"
        ),
        {"id": exam_id},
    ).one()
    question_rows = db.execute(
        text(
            "SELECT q.id, q.exam_template_id, q.question_text, q.position, "
            "q.score, q.image_reference FROM exam_template_questions q "
            "JOIN exams e ON e.exam_template_id = q.exam_template_id "
            "WHERE e.id = :id ORDER BY q.id"
        ),
        {"id": exam_id},
    ).all()
    option_rows = db.execute(
        text(
            "SELECT o.id, o.exam_template_question_id, o.option_text, "
            "o.is_correct, o.position FROM exam_template_question_options o "
            "JOIN exam_template_questions q "
            "ON q.id = o.exam_template_question_id "
            "JOIN exams e ON e.exam_template_id = q.exam_template_id "
            "WHERE e.id = :id ORDER BY o.id"
        ),
        {"id": exam_id},
    ).all()
    return (tuple(exam_row), tuple(question_rows), tuple(option_rows))


# ---------------------------------------------------------------------------
# Exam existence
# ---------------------------------------------------------------------------


def test_missing_exam_raises_not_found(db: Session) -> None:
    with pytest.raises(ExamPublicationNotFoundError):
        validate_exam_for_publication(db, exam_id=999)


def test_missing_exam_error_is_a_publication_validation_error(db: Session) -> None:
    from app.services.exam_publication_validation import ExamPublicationValidationError

    with pytest.raises(ExamPublicationValidationError):
        validate_exam_for_publication(db, exam_id=999)


def test_missing_exam_does_not_create_anything(db: Session) -> None:
    with pytest.raises(ExamPublicationNotFoundError):
        validate_exam_for_publication(db, exam_id=999)

    assert db.execute(text("SELECT COUNT(*) FROM exams")).scalar_one() == 0


# ---------------------------------------------------------------------------
# Exam-level: question presence
# ---------------------------------------------------------------------------


def test_exam_with_no_questions_is_not_publishable(db: Session) -> None:
    exam = make_exam(db)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["no_questions"]
    assert result.violations[0].question_id is None


def test_exam_with_one_valid_question_is_publishable(db: Session) -> None:
    exam = make_exam(db)
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert result.violations == ()
    assert result.exam_id == exam.id


def test_exam_without_a_template_is_not_publishable(db: Session) -> None:
    exam = make_exam(db, use_template=False)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["template_not_found"]
    assert result.violations[0].question_id is None


def test_exam_with_a_nonexistent_template_is_not_publishable(db: Session) -> None:
    exam = make_exam(db)
    exam.exam_template_id = 999

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["template_not_found"]


def test_exam_with_two_valid_questions_is_publishable(db: Session) -> None:
    exam = make_exam(db)
    make_question(db, exam, text_value="First?")
    make_question(db, exam, text_value="Second?")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


# ---------------------------------------------------------------------------
# Question-level: option count (FR-02, DD-03)
# ---------------------------------------------------------------------------


def test_question_with_one_option_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[("Only", True)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    # A single correct option is still exactly one, so only the count is wrong.
    assert codes_for_question(result, question.id) == ["question_option_count"]


def test_question_with_two_options_is_accepted(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(
        db, exam, options=[("A", True), ("B", False)]
    )

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert codes_for_question(result, question.id) == []


def test_question_with_six_options_is_accepted(db: Session) -> None:
    exam = make_exam(db)
    make_question(
        db,
        exam,
        options=[
            ("A", True),
            ("B", False),
            ("C", False),
            ("D", False),
            ("E", False),
            ("F", False),
        ],
    )

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


def test_question_with_seven_options_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(
        db,
        exam,
        options=[
            ("A", True),
            ("B", False),
            ("C", False),
            ("D", False),
            ("E", False),
            ("F", False),
            ("G", False),
        ],
    )

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == ["question_option_count"]


def test_question_with_no_options_is_rejected_without_error(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    # Zero options also means zero correct options, so both rules fire.
    assert codes_for_question(result, question.id) == [
        "question_option_count",
        "question_correct_option_count",
    ]


# ---------------------------------------------------------------------------
# Question-level: text (FR-02)
# ---------------------------------------------------------------------------


def test_empty_question_text_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, text_value="")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert "question_text_empty" in codes_for_question(result, question.id)


def test_whitespace_only_question_text_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, text_value="   \t  \n ")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert "question_text_empty" in codes_for_question(result, question.id)


def test_empty_option_text_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[("", True), ("B", False)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert "option_text_empty" in codes_for_question(result, question.id)


def test_whitespace_only_option_text_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[("A", True), ("   ", False)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert "option_text_empty" in codes_for_question(result, question.id)


# ---------------------------------------------------------------------------
# Question-level: exactly one correct option (FR-02, DD-03)
# ---------------------------------------------------------------------------


def test_question_with_zero_correct_options_is_rejected(db: Session) -> None:
    """The database only enforces *at most* one correct option, never *at least*.

    This is the case the PostgreSQL partial unique index cannot catch, so the
    service must. It is asserted here on SQLite deliberately.
    """

    exam = make_exam(db)
    question = make_question(db, exam, options=[("A", False), ("B", False)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == [
        "question_correct_option_count"
    ]


def test_question_with_exactly_one_correct_option_is_accepted(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[("A", False), ("B", True)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert codes_for_question(result, question.id) == []


def test_question_with_multiple_correct_options_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, options=[("A", True), ("B", True)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == [
        "question_correct_option_count"
    ]


def test_question_with_all_options_correct_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(
        db, exam, options=[("A", True), ("B", True), ("C", True)]
    )

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == [
        "question_correct_option_count"
    ]


# ---------------------------------------------------------------------------
# Question-level: score (FR-02, DD-03)
# ---------------------------------------------------------------------------


def test_zero_score_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, score=0)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == [
        "question_score_not_positive"
    ]


def test_negative_score_is_rejected(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, score=-1)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, question.id) == [
        "question_score_not_positive"
    ]


def test_positive_score_is_accepted(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam, score=1)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert codes_for_question(result, question.id) == []


def test_large_positive_score_is_accepted(db: Session) -> None:
    """No total-score or maximum-score rule exists in the PRD for publication."""

    exam = make_exam(db)
    make_question(db, exam, score=1000)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


# ---------------------------------------------------------------------------
# Exam-level: duration (FR-04, DD-01)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("duration", [20, 21, 25])
def test_duration_inside_range_is_accepted(db: Session, duration: int) -> None:
    exam = make_exam(db, duration_minutes=duration)
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


@pytest.mark.parametrize("duration", [19, 26, 0, -5])
def test_duration_outside_range_is_rejected(db: Session, duration: int) -> None:
    exam = make_exam(db, duration_minutes=duration)
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["exam_duration_out_of_range"]
    assert result.violations[0].question_id is None


# ---------------------------------------------------------------------------
# Exam-level: availability window (FR-08)
# ---------------------------------------------------------------------------


def test_window_ending_after_start_is_accepted(db: Session) -> None:
    exam = make_exam(
        db,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_FROM + timedelta(minutes=1),
    )
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


def test_window_with_equal_ends_is_rejected(db: Session) -> None:
    exam = make_exam(
        db,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_FROM,
    )
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["exam_window_invalid"]


def test_reversed_window_is_rejected(db: Session) -> None:
    exam = make_exam(
        db,
        available_from=AVAILABLE_UNTIL,
        available_until=AVAILABLE_FROM,
    )
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes(result) == ["exam_window_invalid"]


def test_past_available_from_with_valid_window_is_accepted(db: Session) -> None:
    """FR-08 requires only that the window end follows the start.

    The PRD never requires ``available_from`` to be in the future, so an exam
    whose window opened in the past is still publishable. This test exists to
    stop that rule being invented later.
    """

    long_ago = datetime(2020, 1, 1, 0, 0, tzinfo=timezone.utc)
    exam = make_exam(
        db,
        available_from=long_ago,
        available_until=long_ago + timedelta(days=30),
    )
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


# ---------------------------------------------------------------------------
# Multiple questions
# ---------------------------------------------------------------------------


def test_one_invalid_question_makes_the_whole_exam_unpublishable(db: Session) -> None:
    exam = make_exam(db)
    first = make_question(db, exam, text_value="Valid one?")
    invalid = make_question(
        db, exam, text_value="Invalid?", options=[("A", True), ("B", True)]
    )
    third = make_question(db, exam, text_value="Valid two?")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert codes_for_question(result, invalid.id) == [
        "question_correct_option_count"
    ]
    assert codes_for_question(result, first.id) == []
    assert codes_for_question(result, third.id) == []


def test_all_violations_are_collected_not_short_circuited(db: Session) -> None:
    """FR-08 shows errors to HR, so HR needs the whole list in one pass."""

    exam = make_exam(db, duration_minutes=19)
    make_question(db, exam, text_value="", score=0, options=[("A", False)])

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is False
    assert set(codes(result)) == {
        "exam_duration_out_of_range",
        "question_text_empty",
        "question_score_not_positive",
        "question_option_count",
        "question_correct_option_count",
    }


def test_violations_are_reported_per_question(db: Session) -> None:
    exam = make_exam(db)
    first = make_question(db, exam, score=0)
    second = make_question(db, exam, text_value="")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert codes_for_question(result, first.id) == ["question_score_not_positive"]
    assert codes_for_question(result, second.id) == ["question_text_empty"]


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------


def test_result_is_deterministic_across_repeated_runs(db: Session) -> None:
    exam = make_exam(db, duration_minutes=19)
    make_question(db, exam, text_value="", score=0, options=[("A", False)])
    make_question(db, exam, options=[("A", True), ("B", True)])

    first = validate_exam_for_publication(db, exam_id=exam.id)
    second = validate_exam_for_publication(db, exam_id=exam.id)

    assert first == second


def test_violation_order_is_stable(db: Session) -> None:
    """Exam-level violations come first, then questions in ascending id order."""

    exam = make_exam(db, duration_minutes=19)
    first = make_question(db, exam, score=0)
    second = make_question(db, exam, text_value="")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert [violation.question_id for violation in result.violations] == [
        None,
        first.id,
        second.id,
    ]


# ---------------------------------------------------------------------------
# Snapshot independence
# ---------------------------------------------------------------------------


def test_validation_reads_the_exam_associated_template(db: Session) -> None:
    """The source-template content is the Exam's publication content."""

    template_id = make_template(db)
    make_template_question(db, template_id, question_text="Template question")
    exam = make_exam(db, exam_template_id=template_id)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert result.violations == ()


def test_editing_template_changes_publication_validation(db: Session) -> None:
    template_id = make_template(db)
    template_question_id = make_template_question(db, template_id)

    exam = make_exam(db, exam_template_id=template_id)
    before = validate_exam_for_publication(db, exam_id=exam.id)
    assert before.is_publishable is True

    # Break the template question: wrong score, no correct option, one option.
    db.execute(
        text("UPDATE exam_template_questions SET score = 0 WHERE id = :id"),
        {"id": template_question_id},
    )
    db.execute(
        text(
            "UPDATE exam_template_question_options SET is_correct = 0 "
            "WHERE exam_template_question_id = :id"
        ),
        {"id": template_question_id},
    )
    db.flush()

    after = validate_exam_for_publication(db, exam_id=exam.id)

    assert after.is_publishable is False
    assert codes_for_question(after, template_question_id) == [
        "question_score_not_positive",
        "question_correct_option_count",
    ]


def test_deleting_all_template_questions_makes_exam_unpublishable(db: Session) -> None:
    template_id = make_template(db)
    template_question_id = make_template_question(db, template_id)

    exam = make_exam(db, exam_template_id=template_id)
    before = validate_exam_for_publication(db, exam_id=exam.id)
    assert before.is_publishable is True

    db.execute(
        text("DELETE FROM exam_template_question_options "
             "WHERE exam_template_question_id = :id"),
        {"id": template_question_id},
    )
    db.execute(
        text("DELETE FROM exam_template_questions WHERE id = :id"),
        {"id": template_question_id},
    )
    db.flush()

    after = validate_exam_for_publication(db, exam_id=exam.id)

    assert after.is_publishable is False
    assert codes(after) == ["no_questions"]


def test_template_questions_are_validated_without_creating_snapshots(db: Session) -> None:
    template_id = make_template(db)
    make_template_question(db, template_id, position=1)

    exam = make_exam(db, exam_template_id=template_id)
    make_template_question(db, template_id, position=2, question_text="Second")

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True
    assert db.execute(
        text("SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id"),
        {"id": template_id},
    ).scalar_one() == 2


def test_validation_uses_template_models_not_candidate_snapshot_models() -> None:
    """The service reads source content and never imports candidate snapshots.

    Asserted at source level so a future edit cannot quietly reintroduce a
    template dependency that the behavioural tests would not catch.
    """

    source = SERVICE_MODULE.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                imported_names.add(alias.name)
            if node.module:
                imported_names.add(node.module)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported_names.add(alias.name)

    forbidden = {"ExamQuestion", "ExamQuestionOption"}
    assert not (imported_names & forbidden), (
        f"publication validation must not import Candidate Snapshot models: "
        f"{imported_names & forbidden}"
    )
    assert "ExamTemplateQuestion" in imported_names


# ---------------------------------------------------------------------------
# Purity: no writes, no commits, no mutation
# ---------------------------------------------------------------------------


def test_passing_validation_does_not_change_any_row(db: Session) -> None:
    exam = make_exam(db)
    make_question(db, exam)
    before = exam_snapshot(db, exam.id)

    result = validate_exam_for_publication(db, exam_id=exam.id)
    assert result.is_publishable is True

    assert exam_snapshot(db, exam.id) == before


def test_failing_validation_does_not_change_any_row(db: Session) -> None:
    exam = make_exam(db, duration_minutes=19)
    make_question(db, exam, score=0)
    before = exam_snapshot(db, exam.id)

    result = validate_exam_for_publication(db, exam_id=exam.id)
    assert result.is_publishable is False

    assert exam_snapshot(db, exam.id) == before


def test_failing_validation_leaves_status_created(db: Session) -> None:
    """FR-08: when validation fails the exam remains in ``Created``."""

    exam = make_exam(db)
    make_question(db, exam, options=[("A", False), ("B", False)])

    result = validate_exam_for_publication(db, exam_id=exam.id)
    assert result.is_publishable is False

    status = db.execute(
        text("SELECT status FROM exams WHERE id = :id"), {"id": exam.id}
    ).scalar_one()
    assert status == ExamStatus.CREATED.value


def test_validation_does_not_commit(db: Session) -> None:
    """Validation must not take transaction ownership from the caller."""

    exam = make_exam(db)
    make_question(db, exam)

    # Leave an uncommitted marker row in the caller's transaction.
    db.execute(
        text(
            "INSERT INTO users (id, username, password_hash, first_name, "
            "last_name, position) VALUES (2, 'hr2', 'hash', 'C', 'D', 'Recruiter')"
        )
    )

    validate_exam_for_publication(db, exam_id=exam.id)

    # A commit inside the service would have persisted the marker beyond the
    # session's control; a rollback would have discarded it. Neither happened.
    assert db.execute(
        text("SELECT COUNT(*) FROM users WHERE id = 2")
    ).scalar_one() == 1
    assert db.in_transaction()


def test_validation_does_not_commit_pending_changes(db: Session) -> None:
    """A pending change must still be discardable after validation.

    Asserting "no flush" would be wrong: any SELECT triggers SQLAlchemy's
    autoflush, and the service must SELECT. What matters is that the service does
    not *commit*, so a caller rollback after validation must still discard the
    change. If the service had committed, the rollback would leave it in place.
    """

    exam = make_exam(db)
    question = make_question(db, exam)

    # Persist the setup so the rollback below can only affect the change made
    # after it, not the fixture's own inserts.
    db.commit()

    question.question_text = "Changed but not committed"

    validate_exam_for_publication(db, exam_id=exam.id)

    db.rollback()

    reloaded = db.execute(
        text("SELECT question_text FROM exam_template_questions WHERE id = :id"),
        {"id": question.id},
    ).scalar_one()
    assert reloaded == "What is 2 + 2?"


def test_validation_does_not_mutate_the_orm_objects(db: Session) -> None:
    exam = make_exam(db, duration_minutes=19)
    question = make_question(db, exam, score=0)

    validate_exam_for_publication(db, exam_id=exam.id)

    assert exam.duration_minutes == 19
    assert question.score == 0
    assert db.is_modified(exam) is False
    assert db.is_modified(question) is False


# ---------------------------------------------------------------------------
# Lifecycle neutrality: no invented status rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [ExamStatus.CREATED, ExamStatus.PUBLISHED, ExamStatus.CANCELLED],
)
def test_status_does_not_affect_content_validation(
    db: Session, status: ExamStatus
) -> None:
    """The PRD defines no status-based publication guard, so none is applied.

    A valid exam is reported publishable and an invalid one is not, regardless of
    status. This test exists to stop a status rule being invented here; the
    publish-transition task owns that decision.
    """

    valid = make_exam(db, name=f"Valid {status.value}", status=status)
    make_question(db, valid)

    invalid = make_exam(db, name=f"Invalid {status.value}", status=status)
    make_question(db, invalid, options=[("A", False), ("B", False)])

    assert validate_exam_for_publication(db, exam_id=valid.id).is_publishable is True
    assert validate_exam_for_publication(db, exam_id=invalid.id).is_publishable is False


def test_cancelled_exam_with_valid_content_is_not_rejected_for_status(
    db: Session,
) -> None:
    exam = make_exam(db, status=ExamStatus.CANCELLED)
    make_question(db, exam)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.is_publishable is True


# ---------------------------------------------------------------------------
# Safe, useful error details
# ---------------------------------------------------------------------------


def test_violation_details_do_not_echo_content(db: Session) -> None:
    secret_text = "SECRET-QUESTION-TEXT-MARKER"
    secret_option = "SECRET-OPTION-TEXT-MARKER"

    exam = make_exam(db)
    make_question(
        db,
        exam,
        text_value=f"   {secret_text}   ",
        options=[(f"  {secret_option}  ", True), ("", False)],
    )

    result = validate_exam_for_publication(db, exam_id=exam.id)

    for violation in result.violations:
        assert secret_text not in violation.detail
        assert secret_option not in violation.detail


def test_violation_details_are_non_empty_strings(db: Session) -> None:
    exam = make_exam(db, duration_minutes=19)
    make_question(db, exam, score=0)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.violations
    for violation in result.violations:
        assert isinstance(violation.detail, str)
        assert violation.detail.strip()


def test_violation_codes_are_stable_strings(db: Session) -> None:
    exam = make_exam(db)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert result.violations[0].code is ExamPublicationViolationCode.NO_QUESTIONS
    assert result.violations[0].code.value == "no_questions"


def test_result_is_immutable(db: Session) -> None:
    exam = make_exam(db)
    make_question(db, exam, score=0)

    result = validate_exam_for_publication(db, exam_id=exam.id)

    with pytest.raises(Exception):
        result.violations = ()  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Malformed Template data
# ---------------------------------------------------------------------------


def test_question_with_null_score_is_reported_not_raised(db: Session) -> None:
    """A detached or malformed object must produce a violation, not a TypeError."""

    exam = make_exam(db)
    question = make_question(db, exam)
    question.score = None  # type: ignore[assignment]

    # The column is NOT NULL, so autoflush would reject the in-memory value
    # before the service ever sees it. ``no_autoflush`` keeps the malformed
    # value in the identity map, which is what the service must tolerate.
    with db.no_autoflush:
        result = validate_exam_for_publication(db, exam_id=exam.id)

    assert "question_score_not_positive" in codes_for_question(result, question.id)


def test_question_with_null_text_is_reported_not_raised(db: Session) -> None:
    exam = make_exam(db)
    question = make_question(db, exam)
    question.question_text = None  # type: ignore[assignment]

    with db.no_autoflush:
        result = validate_exam_for_publication(db, exam_id=exam.id)

    assert "question_text_empty" in codes_for_question(result, question.id)


def test_boolean_score_is_not_accepted_as_one(db: Session) -> None:
    """``bool`` is an ``int`` subclass; ``True`` must not pass as a score."""

    exam = make_exam(db)
    question = make_question(db, exam)
    question.score = True  # type: ignore[assignment]

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert "question_score_not_positive" in codes_for_question(result, question.id)


def test_boolean_duration_is_not_accepted(db: Session) -> None:
    exam = make_exam(db)
    make_question(db, exam)
    exam.duration_minutes = True  # type: ignore[assignment]

    result = validate_exam_for_publication(db, exam_id=exam.id)

    assert "exam_duration_out_of_range" in codes(result)
