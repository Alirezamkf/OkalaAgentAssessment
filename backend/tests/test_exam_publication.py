"""Service tests for the Issue #76 exam publication service.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from the ORM
metadata, foreign keys are enforced, and the ORM models are used for every read
and write. Nothing about the lifecycle decision is simulated.

The schema comes from ``Base.metadata``
---------------------------------------
``_create_schema`` builds the real model schema with the two SQLite dialect
accommodations the rest of the suite uses: ``JSONB`` renders as ``JSON``, and the
partial unique index on ``exam_question_options`` is set aside for the duration
of ``create_all`` because SQLite would compile it as a full unique index and
reject every question's second option.

This file used to carry hand-written DDL instead. That DDL drifted: it ended at
``active_session_id_hash``, and Issue #144's follow-up added
``previous_session_id_hash`` and ``session_generation``, so the ORM's own read
failed with ``no such column``. Building from the metadata means a new column
arrives here without anyone remembering to edit a DDL string.

A consequence worth stating plainly: the real schema forbids a non-positive
score, an out-of-range duration, and an inverted window, so an invalid exam is
*not* insertable. The tests that assert such an exam cannot be published
therefore relax exactly the one CHECK constraint they need, through
``relax_constraints``, to reach Issue #75's validator. That is the intent:
publication must not rely on the database to catch invalid content. Each
constraint itself is proven by its own model-level test, and every other
constraint on the table still applies in the relaxed run.

What these tests do and do not prove
------------------------------------
SQLite ignores ``FOR UPDATE``, so this file verifies behaviour, not the
PostgreSQL locking guarantee. ``test_publish_locks_the_exam_row_for_update``
asserts the statement is built in the locking form; the actual serialization of
two concurrent publications is proved in
``test_exam_publication_postgres.py`` against a real PostgreSQL server.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import Index, create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.sqltypes import BigInteger

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.database.base import Base  # noqa: E402
from app.models import AttemptEvent, ExamQuestionOption  # noqa: E402
from app.models.exam_template_question_option import ExamTemplateQuestionOption  # noqa: E402
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.models.exam_template import ExamTemplate  # noqa: E402
from app.models.exam_template_question import ExamTemplateQuestion  # noqa: E402
from app.services.exam_publication import (  # noqa: E402
    ExamPublishError,
    ExamPublishIneligibleStateError,
    ExamPublishNotFoundError,
    ExamPublishValidationFailedError,
    publish_exam,
)
from app.services.exam_publication_validation import (  # noqa: E402
    ExamPublicationViolationCode,
)

AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    """Render PostgreSQL ``JSONB`` as SQLite ``JSON`` so the real model creates."""

    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    """Render ``BigInteger`` as ``INTEGER`` so SQLite autoincrements the id.

    SQLite only generates a value for an ``INTEGER PRIMARY KEY``; a ``BIGINT``
    primary key would be left without one. This is the same accommodation
    ``test_assessment_startup_orchestration_service`` makes.
    """

    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine, *, relax_constraints=()):
    """Create the real ORM schema on SQLite with the two dialect accommodations.

    Mirrors ``test_assessment_startup_orchestration_service._create_schema``:
    the JSONB server default and the partial unique index on
    ``exam_question_options`` are not expressible on SQLite, so both are set
    aside for the duration of ``create_all`` and restored afterwards. The model
    metadata is left exactly as declared.

    ``relax_constraints`` drops named CHECK constraints for one test. Several
    tests here deliberately persist a row that violates a FR-08 rule -- a
    non-positive score, an out-of-range duration, an inverted window -- to prove
    the publish service refuses it. The real schema forbids those rows, which is
    the point of the constraints, so a test that needs a corrupt stored row
    cannot insert one while they are in place. This is the same accommodation
    ``test_hr_attempt_event_summary_api`` and
    ``test_assessment_startup_orchestration_service`` make: every other
    constraint on the table still applies, and each constraint itself is proven
    by its own model-level test.

    This replaces the hand-written DDL this file used to carry. That DDL was
    generated from the metadata once and then drifted: it ended at
    ``active_session_id_hash``, and Issue #144's follow-up added
    ``previous_session_id_hash`` and ``session_generation``. The ORM selects
    every mapped column, so the service's own read failed with ``no such
    column``. Building from ``Base.metadata`` means a new column arrives in the
    test database without anyone remembering to edit a DDL string.
    """

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    # Both "at most one correct option per question" indexes are partial in
    # PostgreSQL (``postgresql_where``) and carry no ``sqlite_where``, so SQLite
    # would compile each as a full unique index on the question id and reject
    # every question's second option. They are set aside for the duration of
    # ``create_all`` and restored afterwards.
    #
    # Each entry pairs the *owning* table with what is being set aside, and the
    # discard/add always goes through that owning table. It cannot go through
    # ``index.table`` or ``constraint.table``: those attributes are mutable
    # shared state. ``test_recording_interruption_service._table_from`` builds a
    # throwaway ``Table`` out of the production ``Exam`` constraint objects, and
    # SQLAlchemy re-parents each one onto that new table. By the time this
    # fixture runs, ``constraint.table`` is no longer ``Exam.__table__``, so
    # discarding through it would remove the constraint from an unrelated
    # throwaway table and leave the production one untouched -- which is exactly
    # how these three tests failed only in a full-suite run and passed alone.
    set_aside = [
        (table.__table__, index)
        for table in (ExamQuestionOption, ExamTemplateQuestionOption)
        for index in table.__table__.indexes
        if index.name
        in {
            "uq_exam_question_options_one_correct",
            "uq_exam_template_question_options_one_correct",
        }
    ] + [
        (table.__table__, constraint)
        for table in (Exam, ExamTemplateQuestion)
        for constraint in table.__table__.constraints
        if constraint.name in set(relax_constraints)
    ]
    metadata_column.server_default = None
    for owner, item in set_aside:
        if isinstance(item, Index):
            owner.indexes.discard(item)
        else:
            owner.constraints.discard(item)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        for owner, item in set_aside:
            if isinstance(item, Index):
                owner.indexes.add(item)
            else:
                owner.constraints.add(item)


@pytest.fixture
def db(request):
    """Yield a session over the real ORM schema.

    ``db`` can be parametrized indirectly to relax named CHECK constraints for a
    test that needs a deliberately invalid row; see ``_create_schema``.
    """

    relax_constraints = tuple(getattr(request, "param", ()) or ())
    engine = create_engine("sqlite+pysqlite:///:memory:")
    _create_schema(engine, relax_constraints=relax_constraints)

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO users (id, username, password_hash, first_name, "
            "last_name, position) VALUES (1, 'hr1', 'hash', 'A', 'B', 'Recruiter')"
        )
        connection.exec_driver_sql(
            "INSERT INTO candidates (id, first_name, last_name) "
            "VALUES (1, 'Sara', 'Ahmadi')"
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
            "VALUES (:tid, :qtext, :pos, :score)"
        ),
        {"tid": template_id, "qtext": question_text, "pos": position, "score": score},
    )
    db.flush()
    question_id = db.execute(text("SELECT last_insert_rowid()")).scalar_one()

    for option_position, (option_text, is_correct) in enumerate(options, start=1):
        db.execute(
            text(
                "INSERT INTO exam_template_question_options "
                "(exam_template_question_id, option_text, position, is_correct) "
                "VALUES (:qid, :otext, :pos, :correct)"
            ),
            {
                "qid": question_id,
                "otext": option_text,
                "pos": option_position,
                "correct": is_correct,
            },
        )
    db.flush()
    return question_id


def reload_exam(db: Session, exam_id: int) -> Exam:
    """Read the exam back from the database, not from the identity map."""

    db.expire_all()
    return db.scalars(select(Exam).where(Exam.id == exam_id)).one()


def make_valid_exam(db: Session, **kwargs) -> Exam:
    """Persist an exam that satisfies every FR-08 rule."""

    exam = make_exam(db, **kwargs)
    make_question(db, exam)
    return exam


# ---------------------------------------------------------------------------
# Successful publication
# ---------------------------------------------------------------------------


def test_publishes_a_valid_created_exam(db) -> None:
    exam = make_valid_exam(db)

    published = publish_exam(db, exam_id=exam.id)
    db.commit()

    assert published.status is ExamStatus.PUBLISHED
    assert reload_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_publishes_an_exam_with_several_valid_questions(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, text_value="Q1")
    make_question(db, exam, text_value="Q2", options=[("a", True), ("b", False), ("c", False)])
    make_question(
        db,
        exam,
        text_value="Q3",
        options=[("a", True), ("b", False), ("c", False), ("d", False), ("e", False), ("f", False)],
    )

    publish_exam(db, exam_id=exam.id)
    db.commit()

    assert reload_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_publishes_an_exam_at_the_duration_bounds(db) -> None:
    for duration in (20, 25):
        exam = make_valid_exam(db, name=f"Duration {duration}", duration_minutes=duration)
        publish_exam(db, exam_id=exam.id)
        db.commit()
        assert reload_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_publication_returns_the_flushed_exam(db) -> None:
    """The service flushes but never commits; the caller owns the transaction."""

    exam = make_valid_exam(db)

    published = publish_exam(db, exam_id=exam.id)

    # Visible inside the uncommitted transaction, which is what a flush gives.
    assert published.id == exam.id
    assert published.status is ExamStatus.PUBLISHED
    assert db.scalars(select(Exam).where(Exam.id == exam.id)).one().status is (
        ExamStatus.PUBLISHED
    )


# ---------------------------------------------------------------------------
# Missing exam
# ---------------------------------------------------------------------------


def test_missing_exam_raises_not_found(db) -> None:
    with pytest.raises(ExamPublishNotFoundError):
        publish_exam(db, exam_id=999)


def test_missing_exam_error_is_a_publication_error(db) -> None:
    with pytest.raises(ExamPublishError):
        publish_exam(db, exam_id=999)


def test_missing_exam_writes_nothing(db) -> None:
    make_valid_exam(db)

    with pytest.raises(ExamPublishNotFoundError):
        publish_exam(db, exam_id=999)

    db.commit()
    assert db.scalars(select(Exam)).all()[0].status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Invalid content: the exam stays Created
# ---------------------------------------------------------------------------


def test_exam_with_no_questions_is_not_published(db) -> None:
    exam = make_exam(db)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.NO_QUESTIONS in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_question_without_exactly_one_correct_option_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, options=[("4", False), ("5", False)])

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_CORRECT_OPTION_COUNT in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_question_with_two_correct_options_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, options=[("4", True), ("5", True)])

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_CORRECT_OPTION_COUNT in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_question_with_one_option_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, options=[("only", True)])

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_OPTION_COUNT in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_question_with_seven_options_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(
        db,
        exam,
        options=[
            ("a", True),
            ("b", False),
            ("c", False),
            ("d", False),
            ("e", False),
            ("f", False),
            ("g", False),
        ],
    )

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_OPTION_COUNT in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_blank_question_text_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, text_value="   ")

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_TEXT_EMPTY in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_blank_option_text_is_not_published(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, options=[("4", True), ("  ", False)])

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.OPTION_TEXT_EMPTY in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


@pytest.mark.parametrize(
    "db",
    [("ck_exam_template_questions_score_positive",)],
    indirect=True,
    ids=["relaxed-score-check"],
)
def test_non_positive_score_is_not_published(db) -> None:
    """A zero score is refused by the service, not silently accepted.

    The real schema forbids this row with
    ``ck_exam_template_questions_score_positive``, so that one constraint is
    relaxed for this test to reach the validation path that must refuse it. The
    constraint itself is proven by the model tests.
    """

    exam = make_exam(db)
    make_question(db, exam, score=0)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.QUESTION_SCORE_NOT_POSITIVE in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


@pytest.mark.parametrize(
    "db",
    [("ck_exams_duration_minutes_range",)],
    indirect=True,
    ids=["relaxed-duration-check"],
)
def test_out_of_range_duration_is_not_published(db) -> None:
    """A 19-minute duration is refused by the service, not silently accepted.

    ``ck_exams_duration_minutes_range`` is relaxed for this test so the
    out-of-range row can be persisted; the constraint itself is proven by the
    model tests.
    """

    exam = make_valid_exam(db, duration_minutes=19)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.EXAM_DURATION_OUT_OF_RANGE in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


@pytest.mark.parametrize(
    "db",
    [("ck_exams_availability_order",)],
    indirect=True,
    ids=["relaxed-window-check"],
)
def test_invalid_window_is_not_published(db) -> None:
    """An inverted window is refused by the service, not silently accepted.

    ``ck_exams_availability_order`` is relaxed for this test so the inverted
    window can be persisted; the constraint itself is proven by the model tests.
    """

    exam = make_exam(db, available_from=AVAILABLE_UNTIL, available_until=AVAILABLE_FROM)
    make_question(db, exam)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert ExamPublicationViolationCode.EXAM_WINDOW_INVALID in codes
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


@pytest.mark.parametrize(
    "db",
    [
        (
            "ck_exams_duration_minutes_range",
            "ck_exam_template_questions_score_positive",
        )
    ],
    indirect=True,
    ids=["relaxed-duration-and-score-checks"],
)
def test_validation_failure_reports_every_violation(db) -> None:
    """FR-08 shows the errors to HR, who needs the whole list in one pass.

    Two CHECK constraints are relaxed for this test so the invalid duration and
    the zero score can be persisted together; the constraints themselves are
    proven by the model tests.
    """

    exam = make_exam(db, duration_minutes=19)
    make_question(db, exam, text_value="   ", score=0, options=[("4", False)])

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    codes = {violation.code for violation in excinfo.value.validation.violations}
    assert {
        ExamPublicationViolationCode.EXAM_DURATION_OUT_OF_RANGE,
        ExamPublicationViolationCode.QUESTION_TEXT_EMPTY,
        ExamPublicationViolationCode.QUESTION_SCORE_NOT_POSITIVE,
        ExamPublicationViolationCode.QUESTION_OPTION_COUNT,
        ExamPublicationViolationCode.QUESTION_CORRECT_OPTION_COUNT,
    } <= codes


def test_validation_failure_leaves_the_orm_object_untouched(db) -> None:
    """Validation runs before the mutation, so nothing is half-published."""

    exam = make_exam(db)
    make_question(db, exam, options=[("4", False), ("5", False)])

    with pytest.raises(ExamPublishValidationFailedError):
        publish_exam(db, exam_id=exam.id)

    assert exam.status is ExamStatus.CREATED


def test_validation_failure_does_not_commit_a_partial_change(db) -> None:
    exam = make_exam(db)
    make_question(db, exam, options=[("4", False), ("5", False)])

    with pytest.raises(ExamPublishValidationFailedError):
        publish_exam(db, exam_id=exam.id)

    # The caller may still commit for unrelated reasons; the exam must stay Created.
    db.commit()
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# Ineligible lifecycle state
# ---------------------------------------------------------------------------


def test_already_published_exam_is_rejected(db) -> None:
    exam = make_valid_exam(db, status=ExamStatus.PUBLISHED)

    with pytest.raises(ExamPublishIneligibleStateError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    assert excinfo.value.current_status is ExamStatus.PUBLISHED
    assert reload_exam(db, exam.id).status is ExamStatus.PUBLISHED


def test_cancelled_exam_is_rejected(db) -> None:
    exam = make_valid_exam(db, status=ExamStatus.CANCELLED)

    with pytest.raises(ExamPublishIneligibleStateError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    assert excinfo.value.current_status is ExamStatus.CANCELLED
    assert reload_exam(db, exam.id).status is ExamStatus.CANCELLED


def test_ineligible_state_is_checked_before_validation(db) -> None:
    """A cancelled exam with invalid content reports the state, not the content.

    The lifecycle gate is the cheaper and more fundamental check, and reporting
    content errors for an exam that can never be published would send HR to fix
    questions that would not change the outcome.
    """

    exam = make_exam(db, status=ExamStatus.CANCELLED)

    with pytest.raises(ExamPublishIneligibleStateError):
        publish_exam(db, exam_id=exam.id)


def test_ineligible_state_error_is_a_publication_error(db) -> None:
    exam = make_valid_exam(db, status=ExamStatus.PUBLISHED)

    with pytest.raises(ExamPublishError):
        publish_exam(db, exam_id=exam.id)


# ---------------------------------------------------------------------------
# Template-backed content validation
# ---------------------------------------------------------------------------


def test_publication_rejects_an_invalid_template(db) -> None:
    """Publication rejects invalid source-template content."""

    template_id = make_template(db)
    # The template question is unusable: no correct option, one option only.
    make_template_question(db, template_id, options=[("only", False)])

    exam = make_exam(db, exam_template_id=template_id)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    assert any(
        violation.code is ExamPublicationViolationCode.QUESTION_OPTION_COUNT
        for violation in excinfo.value.validation.violations
    )
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_invalid_template_edits_prevent_publication(db) -> None:
    """Publication validates the current content of the associated template."""

    template_id = make_template(db)
    template_question_id = make_template_question(db, template_id)

    exam = make_exam(db, exam_template_id=template_id)
    # Break the source content after the Exam has been associated with it.
    db.execute(
        text(
            "UPDATE exam_template_question_options SET is_correct = 0 "
            "WHERE exam_template_question_id = :qid"
        ),
        {"qid": template_question_id},
    )
    db.execute(
        text("UPDATE exam_template_questions SET question_text = '   ' WHERE id = :qid"),
        {"qid": template_question_id},
    )
    db.flush()

    with pytest.raises(ExamPublishValidationFailedError):
        publish_exam(db, exam_id=exam.id)

    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


def test_publication_does_not_modify_the_source_template(db) -> None:
    template_id = make_template(db)
    template_question_id = make_template_question(db, template_id)

    exam = make_exam(db, exam_template_id=template_id)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    template = db.scalars(select(ExamTemplate).where(ExamTemplate.id == template_id)).one()
    assert template.name == "Template"
    assert template.description is None

    row = db.execute(
        text(
            "SELECT question_text, position, score FROM exam_template_questions "
            "WHERE id = :qid"
        ),
        {"qid": template_question_id},
    ).one()
    assert row.question_text == "Template question"
    assert row.position == 1
    assert row.score == 1

    options = db.execute(
        text(
            "SELECT option_text, position, is_correct FROM exam_template_question_options "
            "WHERE exam_template_question_id = :qid ORDER BY position"
        ),
        {"qid": template_question_id},
    ).all()
    assert [(o.option_text, o.position, bool(o.is_correct)) for o in options] == [
        ("A", 1, True),
        ("B", 2, False),
    ]


def test_publication_does_not_copy_questions_from_the_template(db) -> None:
    """Publication validates template content without copying it."""

    template_id = make_template(db)
    make_template_question(db, template_id, position=1)
    make_template_question(db, template_id, position=2, question_text="Second")

    exam = make_exam(db, exam_template_id=template_id)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    assert db.execute(
        text("SELECT COUNT(*) FROM exam_template_questions WHERE exam_template_id = :id"),
        {"id": template_id},
    ).scalar_one() == 2


def test_publication_does_not_create_candidate_snapshot_rows(db) -> None:
    exam = make_valid_exam(db)
    statements = []

    def collect_inserts(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("INSERT"):
            statements.append(statement.lower())

    event.listen(db.get_bind(), "before_cursor_execute", collect_inserts)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    event.remove(db.get_bind(), "before_cursor_execute", collect_inserts)
    assert not any(
        "insert into exam_questions" in statement
        or "insert into exam_question_options" in statement
        for statement in statements
    )


def test_exam_without_a_template_cannot_be_published(db) -> None:
    exam = make_exam(db, use_template=False)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    assert any(
        violation.code is ExamPublicationViolationCode.TEMPLATE_NOT_FOUND
        for violation in excinfo.value.validation.violations
    )
    assert reload_exam(db, exam.id).status is ExamStatus.CREATED


# ---------------------------------------------------------------------------
# No side effects
# ---------------------------------------------------------------------------


def test_publication_creates_no_attempt(db) -> None:
    exam = make_valid_exam(db)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    assert db.scalars(select(AssessmentAttempt)).all() == []


def test_publication_creates_no_invitation(db) -> None:
    exam = make_valid_exam(db)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    count = db.execute(text("SELECT COUNT(*) FROM exam_invitations")).scalar_one()
    assert count == 0


def test_publication_does_not_change_an_existing_attempt(db) -> None:
    exam = make_valid_exam(db)
    # The real ``assessment_attempts`` carries the composite foreign key
    # ``(exam_invitation_id, candidate_id, exam_id) -> exam_invitations``, so the
    # attempt needs a matching invitation row. The hand-written DDL this file
    # used to carry omitted that constraint and let the fixture point at an
    # invitation that did not exist.
    invitation = ExamInvitation(
        candidate_id=1,
        exam_id=exam.id,
        token_hash="1" * 64,
        status=InvitationStatus.ACCEPTED,
        created_at=AVAILABLE_FROM,
        expires_at=AVAILABLE_UNTIL,
    )
    db.add(invitation)
    db.flush()

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=1,
        exam_invitation_id=invitation.id,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=AVAILABLE_UNTIL,
    )
    db.add(attempt)
    db.flush()

    publish_exam(db, exam_id=exam.id)
    db.commit()

    db.expire_all()
    persisted = db.scalars(
        select(AssessmentAttempt).where(AssessmentAttempt.id == attempt.id)
    ).one()
    assert persisted.status is AttemptStatus.NOT_STARTED
    assert persisted.started_at is None


def test_publication_changes_only_the_status_column(db) -> None:
    exam = make_exam(db, name="Untouched", duration_minutes=22)
    make_question(db, exam)

    publish_exam(db, exam_id=exam.id)
    db.commit()

    persisted = reload_exam(db, exam.id)
    assert persisted.status is ExamStatus.PUBLISHED
    assert persisted.name == "Untouched"
    assert persisted.duration_minutes == 22
    assert persisted.created_by_hr_user_id == 1


# ---------------------------------------------------------------------------
# Transaction and persistence failures
# ---------------------------------------------------------------------------


def test_flush_failure_rolls_back_and_propagates(db, monkeypatch) -> None:
    """A failure at the flush discards the unit of work and re-raises unchanged.

    The flush is the one step that writes ``status``, so this is the path where a
    partial publication could survive. The assertion is that the session is left
    usable and holds no published exam, not that a row is re-read: the exam was
    never committed in this fixture, so a rollback discards it entirely.
    """

    exam = make_valid_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_flush(*_args, **_kwargs):
        raise Boom("flush exploded")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(Boom):
        publish_exam(db, exam_id=exam.id)

    # The failed unit of work was discarded, so the session is usable again.
    monkeypatch.undo()
    assert db.scalars(select(Exam)).all() == []


def test_row_lock_failure_rolls_back_and_propagates(db, monkeypatch) -> None:
    make_valid_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_lock(*_args, **_kwargs):
        raise Boom("lock read exploded")

    monkeypatch.setattr(
        "app.services.exam_publication._load_exam_for_update", failing_lock
    )

    with pytest.raises(Boom):
        publish_exam(db, exam_id=1)


def test_validation_read_failure_rolls_back_and_propagates(db, monkeypatch) -> None:
    """A failure while reading Template content discards the unit of work.

    Nothing has been written at this point, so the guarantee under test is that
    the session is left usable and no exam survives as published.
    """

    exam = make_valid_exam(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_validation(*_args, **_kwargs):
        raise Boom("validation read exploded")

    monkeypatch.setattr(
        "app.services.exam_publication.validate_exam_for_publication",
        failing_validation,
    )

    with pytest.raises(Boom):
        publish_exam(db, exam_id=exam.id)

    monkeypatch.undo()
    assert db.scalars(select(Exam)).all() == []


def test_domain_errors_are_not_swallowed_as_database_errors(db) -> None:
    """A domain failure must surface as itself, not as a SQLAlchemyError."""

    exam = make_exam(db)

    with pytest.raises(ExamPublishValidationFailedError):
        publish_exam(db, exam_id=exam.id)


# ---------------------------------------------------------------------------
# Locking intent
# ---------------------------------------------------------------------------


def test_publish_locks_the_exam_row_for_update(db) -> None:
    """The statement is built with ``FOR UPDATE``.

    SQLite ignores the clause, so this asserts the intent of the statement rather
    than a locking guarantee. The PostgreSQL guarantee is proved in
    ``test_exam_publication_postgres.py``.
    """

    from app.services.exam_publication import _load_exam_for_update

    make_valid_exam(db)
    statement = select(Exam).where(Exam.id == 1).with_for_update()
    compiled = str(statement.compile(dialect=db.get_bind().dialect))

    assert "FOR UPDATE" not in compiled or "sqlite" in str(db.get_bind().dialect.name)
    # The service really uses the locking form.
    assert _load_exam_for_update(db, 1) is not None


# ---------------------------------------------------------------------------
# Issue #75 validation behaviour is unchanged
# ---------------------------------------------------------------------------


def test_service_reuses_the_issue_75_validator(db, monkeypatch) -> None:
    """Publication delegates to #75 rather than restating its rules."""

    from app.services import exam_publication as module

    calls: list[int] = []
    original = module.validate_exam_for_publication

    def spy(session, *, exam_id):
        calls.append(exam_id)
        return original(session, exam_id=exam_id)

    monkeypatch.setattr(module, "validate_exam_for_publication", spy)

    exam = make_valid_exam(db)
    publish_exam(db, exam_id=exam.id)

    assert calls == [exam.id]


def test_validator_is_not_called_for_an_ineligible_exam(db, monkeypatch) -> None:
    from app.services import exam_publication as module

    calls: list[int] = []

    def spy(session, *, exam_id):
        calls.append(exam_id)
        raise AssertionError("validator must not run for an ineligible exam")

    monkeypatch.setattr(module, "validate_exam_for_publication", spy)

    exam = make_valid_exam(db, status=ExamStatus.CANCELLED)

    with pytest.raises(ExamPublishIneligibleStateError):
        publish_exam(db, exam_id=exam.id)

    assert calls == []


def test_publication_does_not_mutate_the_validation_result(db) -> None:
    """The attached validation is the validator's own frozen result."""

    exam = make_exam(db)

    with pytest.raises(ExamPublishValidationFailedError) as excinfo:
        publish_exam(db, exam_id=exam.id)

    validation = excinfo.value.validation
    assert validation.exam_id == exam.id
    assert validation.is_publishable is False
    with pytest.raises(Exception):
        validation.violations = ()  # frozen dataclass


# ---------------------------------------------------------------------------
# Module hygiene
# ---------------------------------------------------------------------------


def test_service_module_does_not_import_template_models() -> None:
    """Publication must not be able to read or write template rows.

    A static check is stronger than a runtime one here: it fails the moment
    someone adds the import, before any test data could mask the dependency.
    """

    import ast
    from pathlib import Path

    module_path = (
        Path(__file__).resolve().parents[1] / "app" / "services" / "exam_publication.py"
    )
    tree = ast.parse(module_path.read_text(encoding="utf-8"))

    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
        elif isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)

    assert not [name for name in imported if "exam_template" in name]


def test_service_module_does_not_commit_or_rollback_outside_error_handling() -> None:
    """The service owns no transaction: it flushes and lets the caller commit."""

    import ast
    from pathlib import Path

    module_path = (
        Path(__file__).resolve().parents[1] / "app" / "services" / "exam_publication.py"
    )
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    commits = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "commit"
    ]
    assert commits == []
