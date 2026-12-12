"""Focused tests for the read-only Issue #148 review summary."""

import ast
from datetime import datetime, timezone

import pytest
from sqlalchemy import Column, MetaData, Table, create_engine, event, insert
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.sqltypes import BigInteger

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer
from app.services import candidate_pre_submission_review as review


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _sqlite_table(model, metadata):
    """Build test-only tables from mapped columns without production DDL edits.

    The omitted constraints let the tests inject duplicate and foreign rows to
    prove the service query itself scopes and deduplicates its counts.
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
    return Table(model.__tablename__, metadata, *columns)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    for model in (AssessmentAttempt, AttemptQuestionOrder, CandidateAnswer):
        _sqlite_table(model, metadata)
    metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def seed_attempt(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    ordered_question_ids=(101, 102, 103),
    answers=(),
    attempt_id=1,
    invitation_id=31,
):
    now = datetime(2026, 12, 10, tzinfo=timezone.utc)
    db.execute(
        insert(AssessmentAttempt.__table__).values(
            id=attempt_id,
            exam_id=11,
            candidate_id=21,
            exam_invitation_id=invitation_id,
            status=status,
            created_at=now,
            current_question_position=2,
            deadline_at=now,
            hr_decision="Unset",
        )
    )
    db.execute(
        insert(AttemptQuestionOrder.__table__),
        [
            {
                "id": index,
                "attempt_id": attempt_id,
                "exam_invitation_id": invitation_id,
                "exam_question_id": question_id,
                "position": index,
            }
            for index, question_id in enumerate(ordered_question_ids, start=1)
        ],
    )
    if answers:
        db.execute(
            insert(CandidateAnswer.__table__),
            [
                {
                    "id": index,
                    "attempt_id": answer_attempt_id,
                    "exam_question_id": question_id,
                    "selected_option_id": selected_option_id,
                    "submitted_at": now,
                }
                for index, (answer_attempt_id, question_id, selected_option_id) in enumerate(
                    answers, start=1
                )
            ],
        )
    return attempt_id


def test_fully_answered_attempt_returns_only_the_three_counts(db):
    attempt_id = seed_attempt(
        db,
        answers=((1, 101, 1001), (1, 102, 1002), (1, 103, 1003)),
    )

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert result == review.CandidatePreSubmissionReview(3, 3, 0)
    assert set(result.__dataclass_fields__) == {
        "total_questions",
        "answered_questions",
        "unanswered_questions",
    }


def test_partially_answered_attempt_counts_remaining_questions_as_unanswered(db):
    attempt_id = seed_attempt(db, answers=((1, 102, 1002),))

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert (result.total_questions, result.answered_questions, result.unanswered_questions) == (
        3,
        1,
        2,
    )


def test_no_answer_rows_means_every_ordered_question_is_unanswered(db):
    attempt_id = seed_attempt(db)

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert (result.total_questions, result.answered_questions, result.unanswered_questions) == (
        3,
        0,
        3,
    )


def test_unvisited_questions_are_included_in_the_unanswered_count(db):
    attempt_id = seed_attempt(db, ordered_question_ids=(101, 102, 103, 104))

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert result.total_questions == 4
    assert result.unanswered_questions == 4


def test_cleared_answer_is_unanswered(db):
    attempt_id = seed_attempt(db, answers=((1, 101, None),))

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert (result.total_questions, result.answered_questions, result.unanswered_questions) == (
        3,
        0,
        3,
    )


def test_duplicate_order_and_foreign_answer_rows_cannot_inflate_counts(db):
    attempt_id = seed_attempt(
        db,
        ordered_question_ids=(101, 101, 102),
        answers=(
            (1, 101, 1001),
            (1, 101, 1002),  # duplicate answer for a snapshot question
            (1, 999, 1003),  # question is not in this attempt's order
            (2, 102, 1004),  # correct question, wrong attempt
        ),
    )

    result = review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert (result.total_questions, result.answered_questions, result.unanswered_questions) == (
        2,
        1,
        1,
    )


def test_missing_attempt_is_rejected(db):
    with pytest.raises(review.AttemptNotFoundError):
        review.get_candidate_pre_submission_review(db, 404, 31)


def test_attempt_from_another_invitation_is_rejected(db):
    attempt_id = seed_attempt(db)

    with pytest.raises(review.AttemptNotFoundError):
        review.get_candidate_pre_submission_review(db, attempt_id, 32)


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_every_non_in_progress_status_is_rejected_before_counting(db, status):
    attempt_id = seed_attempt(db, status=status)

    with pytest.raises(review.AttemptNotInProgressError):
        review.get_candidate_pre_submission_review(db, attempt_id, 31)


def test_service_is_read_only_and_preserves_attempt_answer_and_position_state(db):
    attempt_id = seed_attempt(db, answers=((1, 101, 1001), (1, 102, None)))
    writes = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def collect_writes(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    attempt_before = db.get(AssessmentAttempt, attempt_id)
    state_before = (
        attempt_before.status,
        attempt_before.current_question_position,
        attempt_before.deadline_at,
    )
    answers_before = db.execute(
        CandidateAnswer.__table__.select().order_by(CandidateAnswer.id)
    ).all()
    pending_attempt = AssessmentAttempt(
        id=404,
        exam_id=11,
        candidate_id=21,
        exam_invitation_id=31,
        status=AttemptStatus.IN_PROGRESS,
        created_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
        current_question_position=1,
        deadline_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    db.add(pending_attempt)
    transaction_before = db.in_transaction()

    review.get_candidate_pre_submission_review(db, attempt_id, 31)

    assert writes == []
    assert pending_attempt in db.new
    assert db.in_transaction() is transaction_before
    assert (
        attempt_before.status,
        attempt_before.current_question_position,
        attempt_before.deadline_at,
    ) == state_before
    assert db.execute(
        CandidateAnswer.__table__.select().order_by(CandidateAnswer.id)
    ).all() == answers_before


def test_service_does_not_take_transaction_ownership():
    tree = ast.parse(open(review.__file__, encoding="utf-8").read())
    forbidden = {"flush", "commit", "rollback", "begin"}

    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in forbidden
    }

    assert called == set()
