"""Real-session regression tests for the exam-name savepoint ordering.

The pre-existing ``test_exam_name_and_relationships.py`` tests the retry loop
against a fake session whose ``begin_nested`` is a no-op. That fake cannot
observe transaction state, so it happily passed while the helper added the ORM
object *outside* the savepoint. These tests use a real SQLAlchemy session and a
real UNIQUE constraint, which is the only way to see the difference.

No files are created: every test builds an in-memory SQLite database.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError, PendingRollbackError
from sqlalchemy.orm import Session

from app.models.exam import Exam
from app.services.exam_name import (
    ExamNameConflictError,
    create_exam_with_unique_name,
)

AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)

# Mirrors the constraints the alembic migration puts on ``exams`` that matter
# here: the primary key, the NOT NULL columns, and the name UNIQUE constraint.
EXAMS_DDL = (
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))"
)


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        connection.exec_driver_sql(EXAMS_DDL)

    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_exam(name: str) -> Exam:
    return Exam(
        name=name,
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=1,
    )


def seed(db: Session, *names: str) -> None:
    for name in names:
        db.add(make_exam(name))
    db.commit()


def test_successful_allocation_persists_the_record(db: Session) -> None:
    exam = create_exam_with_unique_name(db, "20261201", make_exam)
    db.commit()

    assert exam.name == "20261201"
    assert exam.id is not None
    persisted = db.get(Exam, exam.id)
    assert persisted is not None
    assert persisted.name == "20261201"


def test_conflict_rolls_back_the_savepoint_and_session_stays_usable(db: Session) -> None:
    seed(db, "20261201")

    # The base name is taken, so allocation picks "20261201 (2)" and succeeds.
    exam = create_exam_with_unique_name(db, "20261201", make_exam)
    db.commit()

    assert exam.name == "20261201 (2)"
    # The session survived the allocation query after a taken name.
    assert db.query(Exam).count() == 2


def test_session_remains_usable_after_a_failed_savepoint(db: Session) -> None:
    """The defect this regression suite exists for.

    A flush that violates UNIQUE must be contained by the savepoint. Before the
    fix, the object sat outside the savepoint, so the retry's availability query
    raised PendingRollbackError instead of allocating the next suffix.
    """

    seed(db, "20261201")

    def always_conflicting(name: str) -> Exam:
        # Ignores the allocated name and reuses the taken one, forcing the
        # conflict path on every attempt.
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=3)

    # The critical assertion: the session is still usable, not poisoned.
    assert db.query(Exam).count() == 1


def test_next_availability_query_succeeds_after_a_conflict(db: Session) -> None:
    seed(db, "20261201")

    def conflicting_once(name: str) -> Exam:
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", conflicting_once, max_retries=1)

    # A fresh allocation query must work: this is what raised
    # PendingRollbackError before the savepoint ordering was corrected.
    from app.services.exam_name import find_first_available_exam_name

    assert find_first_available_exam_name(db, "20261201") == "20261201 (2)"


def test_retry_allocates_the_next_available_suffix(db: Session) -> None:
    seed(db, "20261201", "20261201 (2)")

    exam = create_exam_with_unique_name(db, "20261201", make_exam)
    db.commit()

    assert exam.name == "20261201 (3)"


def test_repeated_conflicts_raise_the_established_exception(db: Session) -> None:
    seed(db, "20261201")

    def always_conflicting(name: str) -> Exam:
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError) as excinfo:
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=2)

    assert "after 2 attempts" in str(excinfo.value)


def test_unrelated_integrity_error_propagates_without_retry(db: Session) -> None:
    seed(db, "20261201")

    def broken_exam(name: str) -> Exam:
        # duration_minutes violates the CHECK constraint, not the name UNIQUE.
        return Exam(
            name=name,
            duration_minutes=99,
            available_from=AVAILABLE_FROM,
            available_until=AVAILABLE_UNTIL,
            created_by_hr_user_id=1,
        )

    with pytest.raises(IntegrityError):
        create_exam_with_unique_name(db, "20261201", broken_exam, max_retries=5)

    # The unrelated failure must not be retried, so no suffix was consumed.
    assert db.query(Exam).count() == 1


def test_failed_attempt_leaves_no_pending_or_persisted_object(db: Session) -> None:
    seed(db, "20261201")

    def always_conflicting(name: str) -> Exam:
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=2)

    # No orphan is left pending in the session for a later commit to persist.
    assert len(db.new) == 0
    assert db.query(Exam).count() == 1


def test_orphan_is_not_persisted_by_a_later_commit(db: Session) -> None:
    """A failed allocation must not leak a row into the caller's commit."""

    seed(db, "20261201")

    def always_conflicting(name: str) -> Exam:
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=2)

    db.commit()

    assert [row.name for row in db.query(Exam).all()] == ["20261201"]


def test_session_is_not_left_in_a_pending_rollback_state(db: Session) -> None:
    seed(db, "20261201")

    def always_conflicting(name: str) -> Exam:
        return make_exam("20261201")

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=2)

    # Executing any statement proves the transaction was not left invalid.
    try:
        db.query(Exam).count()
    except PendingRollbackError:  # pragma: no cover - the defect being guarded
        pytest.fail("Session was left in a pending-rollback state after a conflict")


def test_gap_filling_still_works_with_a_real_session(db: Session) -> None:
    seed(db, "20261201", "20261201 (2)", "20261201 (4)")

    exam = create_exam_with_unique_name(db, "20261201", make_exam)
    db.commit()

    assert exam.name == "20261201 (3)"


def test_similar_names_do_not_consume_suffixes(db: Session) -> None:
    seed(db, "20261201-copy", "20261201 (2) extra")

    exam = create_exam_with_unique_name(db, "20261201", make_exam)
    db.commit()

    assert exam.name == "20261201"
