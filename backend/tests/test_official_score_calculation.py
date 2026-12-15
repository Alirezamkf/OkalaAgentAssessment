"""Issue #135: official score calculation tests (FR-25, FR-28).

Isolation
---------
``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it. Isolation comes from the private in-memory SQLite engine below,
which is built from the real ORM metadata.

What SQLite does and does not prove
-----------------------------------
These tests prove the calculation, the eligibility rules, the snapshot boundary,
and the idempotency of recomputation. They do **not** prove row locking or real
concurrent serialization: SQLite ignores ``SELECT ... FOR UPDATE``, so a
concurrency test here would assert nothing about PostgreSQL. That guarantee needs
the PostgreSQL suite and is out of scope for this issue.
"""

import copy
import os

# Must precede every ``app.*`` import.
os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue135:issue135@127.0.0.1:1/issue135_test_unused"
)

import ast  # noqa: E402
from datetime import datetime, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import (
    Column,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    create_engine,
    event,
    select,
)  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.services import official_score_calculation as service  # noqa: E402

BASE = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Isolated engine
# ---------------------------------------------------------------------------


def _table_from(model, *, drop_foreign_keys):
    """Build a SQLite table from the ORM's own columns.

    ``id`` is declared ``INTEGER`` because SQLite only autoincrements an
    ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    without a generated value on this dialect. Constraints are carried over as
    independent copies unless ``drop_foreign_keys`` is set, which is needed for
    the parent tables this suite does not create.

    The copies matter. Handing a production ``Constraint`` object to a new
    ``Table`` makes SQLAlchemy re-parent it: ``constraint.table`` is rebound to
    the throwaway table while the object stays in the production table's
    constraint set. Anything that later reaches a constraint through
    ``constraint.table`` -- as ``test_exam_publication`` does when it relaxes a
    CHECK -- then edits the wrong table and the production constraint survives.
    ``copy.copy`` gives each temporary table its own constraint objects, so the
    production metadata is never touched. ``Constraint.copy()`` would do the
    same but is deprecated since 1.4.

    The primary-key flag and nullability must be carried over explicitly. A
    ``Column`` rebuilt from only a name and a type is neither a primary key nor
    autoincrementing, so every insert would fail with a NULL identity key.
    """

    columns = [
        Column(
            column.name,
            INTEGER() if column.primary_key else column.type,
            primary_key=column.primary_key,
            nullable=column.nullable,
            default=column.default,
            server_default=column.server_default,
        )
        for column in model.__table__.columns
    ]
    constraints = [
        copy.copy(constraint)
        for constraint in list(model.__table__.constraints)
        if not isinstance(constraint, PrimaryKeyConstraint)
        and not (
            drop_foreign_keys
            and constraint.__class__.__name__ == "ForeignKeyConstraint"
        )
    ]
    return Table(model.__tablename__, MetaData(), *columns, *constraints)


@pytest.fixture
def engine():
    """In-memory SQLite, created from the real ORM metadata."""

    eng = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(eng, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with eng.begin() as connection:
        _table_from(AssessmentAttempt, drop_foreign_keys=True).create(connection)
        _table_from(ExamQuestion, drop_foreign_keys=True).create(connection)
        _table_from(ExamQuestionOption, drop_foreign_keys=True).create(connection)
        _table_from(AttemptQuestionOrder, drop_foreign_keys=True).create(connection)
        _table_from(CandidateAnswer, drop_foreign_keys=True).create(connection)

    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session that keeps loaded values readable after flush."""

    with Session(engine, expire_on_commit=False) as session:
        yield session


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


def seed_attempt(db, *, status=AttemptStatus.SUBMITTED, exam_id=1, invitation_id=1):
    """One attempt with no questions yet.

    ``invitation_id`` is a parameter because ``uq_assessment_attempts_invitation_id``
    allows only one attempt per invitation, so a test that needs two attempts on
    one exam must give them different invitations.
    """

    attempt = AssessmentAttempt(
        exam_id=exam_id,
        candidate_id=1,
        exam_invitation_id=invitation_id,
        status=status,
        started_at=BASE,
        completed_at=BASE,
        current_question_position=1,
    )
    db.add(attempt)
    db.flush()
    return attempt


def add_question(db, *, invitation_id=1, score=1, correct_position=1, option_count=2):
    """One invitation-owned question with its options, exactly one correct.

    Returns ``(question, correct_option, wrong_option)``.
    """

    question = ExamQuestion(
        exam_invitation_id=invitation_id,
        text="question",
        score=score,
    )
    db.add(question)
    db.flush()

    options = []
    for position in range(1, option_count + 1):
        option = ExamQuestionOption(
            exam_question_id=question.id,
            exam_invitation_id=invitation_id,
            text=f"option {position}",
            is_correct=(position == correct_position),
            position=position,
        )
        db.add(option)
        options.append(option)
    db.flush()

    correct = options[correct_position - 1]
    wrong = next(option for option in options if option is not correct)
    return question, correct, wrong


def assign(db, attempt, question, position):
    """Assign one question to the attempt at a position."""

    db.add(
        AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=attempt.exam_invitation_id,
            exam_question_id=question.id,
            position=position,
        )
    )
    db.flush()


def answer(db, attempt, question, option):
    """Record a selection, or an explicit clear when ``option`` is None."""

    db.add(
        CandidateAnswer(
            attempt_id=attempt.id,
            exam_question_id=question.id,
            selected_option_id=None if option is None else option.id,
            submitted_at=BASE,
        )
    )
    db.flush()


def build_attempt(db, *, status=AttemptStatus.SUBMITTED, weights=(1,)):
    """An attempt with one question per weight, all assigned in order.

    Returns ``(attempt, [(question, correct, wrong), ...])``.
    """

    attempt = seed_attempt(db, status=status)
    questions = []
    for index, weight in enumerate(weights, start=1):
        question, correct, wrong = add_question(db, score=weight)
        assign(db, attempt, question, index)
        questions.append((question, correct, wrong))
    return attempt, questions


def stored_scores(db, attempt_id):
    """Read the two score columns straight from the row, not from the object."""

    return db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == attempt_id
        )
    ).one()


# ---------------------------------------------------------------------------
# Static inspection helpers
# ---------------------------------------------------------------------------


def _imported_names(path):
    """Every name the module binds through an ``import`` statement.

    Parsed from the AST rather than the raw text, so a name mentioned only in a
    docstring is not mistaken for an import.
    """

    tree = ast.parse(open(path, encoding="utf-8").read())
    names = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)

    return names


def _method_calls(path):
    """Every attribute name the module calls as a method, e.g. ``flush``."""

    tree = ast.parse(open(path, encoding="utf-8").read())
    return {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }


# ---------------------------------------------------------------------------
# The scoring rule (FR-25)
# ---------------------------------------------------------------------------


def test_all_correct_answers_earn_every_weight(db):
    """Every correct selection earns its question's weight."""

    attempt, questions = build_attempt(db, weights=(2, 3, 5))
    for question, correct, _ in questions:
        answer(db, attempt, question, correct)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(10)
    assert result.max_score == Decimal(10)
    assert result.correct_question_count == 3
    assert result.assigned_question_count == 3


def test_all_incorrect_answers_earn_nothing(db):
    """A wrong option scores zero, and the maximum still counts the question."""

    attempt, questions = build_attempt(db, weights=(2, 3, 5))
    for question, _, wrong in questions:
        answer(db, attempt, question, wrong)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(10)
    assert result.correct_question_count == 0


def test_partially_answered_attempt_scores_only_the_correct_ones(db):
    """A mix of correct, wrong, and unanswered questions."""

    attempt, questions = build_attempt(db, weights=(2, 3, 5))
    first, second, third = questions

    answer(db, attempt, first[0], first[1])  # correct -> 2
    answer(db, attempt, second[0], second[2])  # wrong   -> 0
    # third is unanswered                            -> 0

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(2)
    assert result.max_score == Decimal(10)
    assert result.correct_question_count == 1


def test_unanswered_questions_score_zero(db):
    """No answer row at all scores zero and does not raise."""

    attempt, questions = build_attempt(db, weights=(4, 6))

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(10)
    assert result.correct_question_count == 0


def test_an_explicitly_cleared_answer_scores_zero(db):
    """A stored row with a NULL selection is a clear, and scores zero."""

    attempt, questions = build_attempt(db, weights=(7,))
    question, _, _ = questions[0]
    answer(db, attempt, question, None)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(7)


def test_mixed_weights_sum_exactly(db):
    """Weights of different sizes sum without drift."""

    attempt, questions = build_attempt(db, weights=(1, 2, 4, 8, 16))
    for question, correct, _ in questions:
        answer(db, attempt, question, correct)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(31)
    assert result.max_score == Decimal(31)


def test_the_score_is_never_negative(db):
    """Every award is a positive weight or zero, so the sum cannot go negative."""

    attempt, questions = build_attempt(db, weights=(3, 3))
    for question, _, wrong in questions:
        answer(db, attempt, question, wrong)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.official_score >= Decimal(0)


# ---------------------------------------------------------------------------
# The snapshot boundary
# ---------------------------------------------------------------------------


def test_a_correct_option_of_another_question_earns_nothing(db):
    """Selecting another question's correct option cannot earn points.

    The option belongs to a different question, so it is not this question's
    correct option and the comparison fails. The composite foreign key refuses
    such a row in a migrated schema; the comparison refuses it independently.
    """

    attempt, questions = build_attempt(db, weights=(5, 5))
    first, second = questions

    # Question one is answered with question two's correct option.
    answer(db, attempt, first[0], second[1])

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(10)


def test_an_unassigned_question_is_excluded_from_the_score_and_max(db):
    """Only questions in the attempt order contribute to either score."""

    attempt = seed_attempt(db)
    assigned_question, assigned_correct, _ = add_question(db, score=2)
    assign(db, attempt, assigned_question, 1)

    # The invitation snapshot includes a question that was not assigned.
    unassigned_question, _, _ = add_question(db, score=99)

    answer(db, attempt, assigned_question, assigned_correct)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(2)
    assert result.assigned_question_count == 1
    assert result.max_score == Decimal(2)
    assert unassigned_question.score == 99


def test_max_score_covers_only_the_invitation_assignment(db):
    """The maximum uses the attempt's exact assigned snapshot."""

    attempt = seed_attempt(db)

    # The invitation snapshot holds four questions, but only two are assigned.
    in_subset = []
    for weight in (2, 3):
        question, correct, wrong = add_question(db, score=weight)
        in_subset.append((question, correct, wrong))
    for weight in (5, 10):
        add_question(db, score=weight)

    # The attempt is assigned only the first two, at positions 1 and 2.
    for position, (question, _, _) in enumerate(in_subset, start=1):
        assign(db, attempt, question, position)

    # The candidate answers the first subset question correctly (earning its
    # weight of 2) and the second one incorrectly (earning nothing).
    answer(db, attempt, in_subset[0][0], in_subset[0][1])
    answer(db, attempt, in_subset[1][0], in_subset[1][2])

    result = service.calculate_official_score(db, attempt.id)

    # Only assigned questions can earn, and only when answered correctly: 2.
    assert result.official_score == Decimal(2)
    assert result.assigned_question_count == 2
    assert result.correct_question_count == 1
    assert result.max_score == Decimal(5)

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score == Decimal(2)
    assert max_score == Decimal(5)


def test_two_invitations_have_independent_snapshot_max_scores(db):
    """Each invitation's maximum uses only the question assigned to it."""

    first_attempt = seed_attempt(db, invitation_id=1)
    second_attempt = seed_attempt(db, invitation_id=2)

    questions = []
    for weight in (4, 6):
        question, correct, wrong = add_question(db, invitation_id=1, score=weight)
        questions.append((question, correct, wrong))
    second_question, second_correct, _ = add_question(
        db,
        invitation_id=2,
        score=10,
    )

    assign(db, first_attempt, questions[0][0], 1)
    assign(db, second_attempt, second_question, 1)

    answer(db, first_attempt, questions[0][0], questions[0][1])  # correct -> 4
    answer(db, second_attempt, second_question, second_correct)  # correct -> 10

    first_result = service.calculate_official_score(db, first_attempt.id)
    second_result = service.calculate_official_score(db, second_attempt.id)

    assert first_result.official_score == Decimal(4)
    assert second_result.official_score == Decimal(10)
    assert first_result.max_score == Decimal(4)
    assert second_result.max_score == Decimal(10)


def test_answer_from_another_attempt_cannot_affect_snapshot_score(db):
    attempt = seed_attempt(db, invitation_id=1)
    other_attempt = seed_attempt(db, invitation_id=2)
    question, correct, _ = add_question(db, invitation_id=1, score=6)
    assign(db, attempt, question, 1)

    answer(db, other_attempt, question, correct)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(6)


def test_the_service_never_references_the_reusable_question_bank():
    """The module imports no template-bank model, so it cannot read one.

    The assigned set comes from ``AttemptQuestionOrder`` joined to
    ``ExamQuestion``. The reusable bank (``ExamTemplate``,
    ``ExamTemplateQuestion``, ``ExamTemplateQuestionOption``) is a different set
    of tables, and this service never imports them.

    The check reads the module's import statements rather than its raw text: the
    docstring names those tables in prose to explain why they are not used, and a
    substring search over the file would flag that explanation as a violation.
    """

    imported = _imported_names(service.__file__)

    assert imported, "the module must import something"
    for name in imported:
        assert "template" not in name.lower(), f"unexpected template-bank import: {name}"
        assert "bank" not in name.lower(), f"unexpected bank import: {name}"

    # The snapshot models it does need are present, so the check above is not
    # passing merely because nothing was parsed.
    assert "ExamQuestion" in imported
    assert "AttemptQuestionOrder" in imported


def test_an_assigned_question_from_another_invitation_is_refused(db):
    """An order row pointing outside the attempt's invitation fails closed."""

    attempt = seed_attempt(db, invitation_id=1)
    foreign_question, _, _ = add_question(db, invitation_id=2, score=5)
    assign(db, attempt, foreign_question, 1)

    with pytest.raises(service.InconsistentQuestionSnapshotError):
        service.calculate_official_score(db, attempt.id)


def test_an_attempt_with_no_assigned_questions_is_refused(db):
    """A zero-question attempt is corrupt, not a legitimate zero score."""

    attempt = seed_attempt(db)

    with pytest.raises(service.EmptyQuestionAssignmentError):
        service.calculate_official_score(db, attempt.id)


def test_a_question_with_no_correct_option_never_awards_its_weight(db):
    """An unanswered question with no correct option still scores zero.

    ``uq_exam_question_options_one_correct`` is a partial unique index, so it
    permits *zero* correct options as well as one. Publication validation requires
    exactly one, but a corrupt row must not be able to award points. Without the
    explicit ``is not None`` guards, an unanswered question whose snapshot has no
    correct option would compare ``None == None`` and earn its weight.
    """

    attempt = seed_attempt(db)
    question = ExamQuestion(
        exam_invitation_id=attempt.exam_invitation_id,
        text="question",
        score=9,
    )
    db.add(question)
    db.flush()
    # Two options, neither of them correct.
    for position in (1, 2):
        db.add(
            ExamQuestionOption(
                exam_question_id=question.id,
                exam_invitation_id=attempt.exam_invitation_id,
                text=f"option {position}",
                is_correct=False,
                position=position,
            )
        )
    db.flush()
    assign(db, attempt, question, 1)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(9)
    assert result.correct_question_count == 0


def test_a_selected_option_on_a_question_with_no_correct_option_scores_zero(db):
    """Selecting an option cannot earn points when no option is marked correct."""

    attempt = seed_attempt(db)
    question = ExamQuestion(
        exam_invitation_id=attempt.exam_invitation_id,
        text="question",
        score=9,
    )
    db.add(question)
    db.flush()
    option = ExamQuestionOption(
        exam_question_id=question.id,
        exam_invitation_id=attempt.exam_invitation_id,
        text="option 1",
        is_correct=False,
        position=1,
    )
    db.add(option)
    db.flush()
    assign(db, attempt, question, 1)
    answer(db, attempt, question, option)

    result = service.calculate_official_score(db, attempt.id)

    assert result.official_score == Decimal(0)
    assert result.max_score == Decimal(9)


# ---------------------------------------------------------------------------
# Eligibility (FR-28)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.SUBMITTED, AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED],
)
def test_every_eligible_status_is_scored(db, status):
    """``Submitted``, ``Timed Out``, and ``Interrupted`` are all scorable."""

    attempt, questions = build_attempt(db, status=status, weights=(3,))
    question, correct, _ = questions[0]
    answer(db, attempt, question, correct)

    result = service.calculate_official_score(db, attempt.id)

    assert result.status is status
    assert result.official_score == Decimal(3)


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS, AttemptStatus.CANCELLED],
)
def test_every_ineligible_status_is_refused(db, status):
    """``Not Started``, ``In Progress``, and ``Cancelled`` are refused."""

    attempt, questions = build_attempt(db, status=status, weights=(3,))
    question, correct, _ = questions[0]
    answer(db, attempt, question, correct)

    with pytest.raises(service.AttemptNotScorableError):
        service.calculate_official_score(db, attempt.id)


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS, AttemptStatus.CANCELLED],
)
def test_a_refused_status_writes_nothing(db, status):
    """A refusal leaves both columns untouched and the status unchanged."""

    attempt, questions = build_attempt(db, status=status, weights=(3,))

    with pytest.raises(service.AttemptNotScorableError):
        service.calculate_official_score(db, attempt.id)

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score is None
    assert max_score is None
    assert attempt.status is status


def test_the_eligible_set_is_exactly_the_three_terminal_statuses(db):
    """The constant matches FR-28 and cannot drift from the reader."""

    assert set(service.ELIGIBLE_STATUSES) == {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    }


def test_a_missing_attempt_is_refused(db):
    """An unknown id is a typed error, not a silent zero."""

    with pytest.raises(service.AttemptNotFoundError):
        service.calculate_official_score(db, 999)


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


def test_both_columns_are_persisted_on_the_attempt(db):
    """The two values land on the row and are read back from it."""

    attempt, questions = build_attempt(db, weights=(2, 4))
    first, second = questions
    answer(db, attempt, first[0], first[1])
    answer(db, attempt, second[0], second[2])

    service.calculate_official_score(db, attempt.id)

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score == Decimal(2)
    assert max_score == Decimal(6)


def test_a_calculated_zero_is_stored_as_zero_and_not_null(db):
    """Zero is a real result and must be distinguishable from "not calculated"."""

    attempt, questions = build_attempt(db, weights=(5,))
    question, _, wrong = questions[0]
    answer(db, attempt, question, wrong)

    service.calculate_official_score(db, attempt.id)

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score is not None
    assert official_score == Decimal("0.00")
    assert max_score == Decimal(5)


def test_an_uncalculated_attempt_keeps_both_columns_null(db):
    """``NULL`` means "not yet calculated" and is preserved."""

    attempt, _ = build_attempt(db, weights=(5,))

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score is None
    assert max_score is None


def test_the_result_matches_the_stored_values_exactly(db):
    """The returned result and the persisted row cannot disagree."""

    attempt, questions = build_attempt(db, weights=(3, 7, 11))
    for question, correct, _ in questions[:2]:
        answer(db, attempt, question, correct)

    result = service.calculate_official_score(db, attempt.id)
    official_score, max_score = stored_scores(db, attempt.id)

    assert result.official_score == official_score
    assert result.max_score == max_score


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_recalculation_produces_identical_values(db):
    """A retry overwrites with the same two numbers."""

    attempt, questions = build_attempt(db, weights=(2, 3, 5))
    answer(db, attempt, questions[0][0], questions[0][1])
    answer(db, attempt, questions[1][0], questions[1][2])

    first = service.calculate_official_score(db, attempt.id)
    second = service.calculate_official_score(db, attempt.id)
    third = service.calculate_official_score(db, attempt.id)

    assert first.official_score == second.official_score == third.official_score
    assert first.max_score == second.max_score == third.max_score
    assert stored_scores(db, attempt.id) == (
        Decimal(2),
        Decimal(10),
    )


def test_recalculation_after_an_answer_change_reflects_the_new_state(db):
    """Recomputation reads persisted state, so it is not a frozen first result."""

    attempt, questions = build_attempt(db, weights=(4,))
    question, correct, wrong = questions[0]

    answer(db, attempt, question, wrong)
    assert service.calculate_official_score(db, attempt.id).official_score == Decimal(0)

    # The stored answer changes; recalculation must follow it.
    stored = db.execute(
        select(CandidateAnswer).where(CandidateAnswer.attempt_id == attempt.id)
    ).scalar_one()
    stored.selected_option_id = correct.id
    db.flush()

    assert service.calculate_official_score(db, attempt.id).official_score == Decimal(4)


# ---------------------------------------------------------------------------
# Transaction ownership and isolation
# ---------------------------------------------------------------------------


def test_the_service_never_commits_or_rolls_back():
    """The caller owns the transaction, so the module must not end it.

    The check walks the module's AST for ``.commit()`` and ``.rollback()`` calls
    instead of searching the text, because the docstring states the rule in prose
    and a substring search would match that sentence.
    """

    calls = _method_calls(service.__file__)

    assert calls, "the module must make some calls"
    assert "commit" not in calls
    assert "rollback" not in calls
    # ``flush`` is the one transaction-adjacent call it is allowed to make.
    assert "flush" in calls


def test_the_service_flushes_once(db, monkeypatch):
    """Both columns are written in a single explicit flush.

    ``autoflush`` is disabled for the duration so the count measures the
    service's own ``flush()`` and not the implicit ones SQLAlchemy emits while
    the test seeds its rows.
    """

    attempt, questions = build_attempt(db, weights=(2,))
    answer(db, attempt, questions[0][0], questions[0][1])

    calls = []
    original_flush = db.flush

    def counting_flush(*args, **kwargs):
        calls.append(1)
        return original_flush(*args, **kwargs)

    monkeypatch.setattr(db, "flush", counting_flush)
    monkeypatch.setattr(db, "autoflush", False)

    service.calculate_official_score(db, attempt.id)

    assert len(calls) == 1


def test_the_tests_run_on_an_in_memory_sqlite_engine(engine):
    """The suite is isolated: no configured database is reachable from here."""

    assert engine.dialect.name == "sqlite"
    # ``str(url)`` percent-encodes the database name, so the raw name is read
    # from the URL's own attribute rather than from its string form.
    assert engine.url.database == ":memory:"
    assert "127.0.0.1:1" in os.environ["DATABASE_URL"]


def test_the_service_does_not_touch_the_configured_engine():
    """The module holds no engine or session factory of its own."""

    source = open(service.__file__, encoding="utf-8").read()

    for forbidden in ("SessionLocal", "create_engine", "connection.engine"):
        assert forbidden not in source
