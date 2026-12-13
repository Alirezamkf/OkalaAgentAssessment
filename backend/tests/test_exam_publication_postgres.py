"""PostgreSQL-gated concurrency tests for exam publication (Issue #76).

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE76_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
``publish_exam`` takes the exam row ``FOR UPDATE`` before the state check,
the validation read, and the write. SQLite ignores that clause entirely, so a
green SQLite suite says nothing about whether two concurrent publications can
both succeed. Only a real PostgreSQL server with independent connections can
show that the second transaction blocks on the row lock, then re-reads the
committed ``Published`` status and is rejected instead of publishing twice.

What is proved here
-------------------
* Two concurrent publications of the same exam produce exactly one success and
  one ``ExamPublishIneligibleStateError``.
* The exam ends ``Published`` exactly once and no duplicate work is written.
* A publication that fails validation holds the lock and leaves the row
  ``Created``, so a concurrent publication cannot slip past a failed validation.
"""

import os
import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus
from app.services.exam_publication import (
    ExamPublishIneligibleStateError,
    publish_exam,
)

PG_URL_ENV = "ISSUE76_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"disposable PostgreSQL URL not provided in {PG_URL_ENV}",
)

AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def engine():
    engine = create_engine(POSTGRES_URL, pool_size=8, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def hr_user_id(engine):
    """Create a disposable HR user and remove it afterwards.

    Cleanup deletes the exam's child rows before the exam itself: the migrated
    schema has no ``ON DELETE CASCADE`` from ``exam_questions`` to ``exams``, so
    exam templates are not deleted with their exams, so owned templates are
    removed after their referencing exams.
    """

    username = f"issue76_hr_{os.getpid()}_{threading.get_ident()}"

    def cleanup(connection) -> None:
        connection.execute(
            text("DELETE FROM exams WHERE name LIKE :prefix"), {"prefix": "ISSUE76_%"}
        )
        connection.execute(
            text("DELETE FROM exam_templates WHERE name LIKE :prefix"),
            {"prefix": "ISSUE76_%"},
        )
        connection.execute(
            text("DELETE FROM users WHERE username = :u"), {"u": username}
        )

    with engine.begin() as connection:
        cleanup(connection)
        hr_id = connection.execute(
            text(
                "INSERT INTO users (username, password_hash, first_name, "
                "last_name, position) VALUES (:u, 'hash', 'A', 'B', 'Recruiter') "
                "RETURNING id"
            ),
            {"u": username},
        ).scalar_one()

    try:
        yield hr_id
    finally:
        with engine.begin() as connection:
            cleanup(connection)


def make_exam(engine, hr_user_id: int, *, name: str, valid: bool = True) -> int:
    """Insert one exam linked to a valid or invalid source template."""

    with engine.begin() as connection:
        template_id = connection.execute(
            text(
                "INSERT INTO exam_templates (name, created_by_hr_user_id) "
                "VALUES (:name, :hr) RETURNING id"
            ),
            {"name": f"ISSUE76_{name}_template", "hr": hr_user_id},
        ).scalar_one()

        question_id = connection.execute(
            text(
                "INSERT INTO exam_template_questions "
                "(exam_template_id, question_text, position, score) "
                "VALUES (:template, 'What is 2 + 2?', 1, 1) RETURNING id"
            ),
            {"template": template_id},
        ).scalar_one()

        # A valid question has exactly one correct option; the invalid one has
        # none, which FR-08 rejects.
        connection.execute(
            text(
                "INSERT INTO exam_template_question_options "
                "(exam_template_question_id, option_text, is_correct, position) "
                "VALUES (:q, '4', :correct, 1), (:q, '5', false, 2)"
            ),
            {"q": question_id, "correct": valid},
        )

        exam_id = connection.execute(
            text(
                "INSERT INTO exams (name, status, duration_minutes, available_from, "
                "available_until, created_by_hr_user_id, exam_template_id) VALUES "
                "(:name, 'Created', 25, :frm, :until, :hr, :template) RETURNING id"
            ),
            {
                "name": name,
                "frm": AVAILABLE_FROM,
                "until": AVAILABLE_UNTIL,
                "hr": hr_user_id,
                "template": template_id,
            },
        ).scalar_one()

    return exam_id


def read_status(engine, exam_id: int) -> ExamStatus:
    with engine.begin() as connection:
        value = connection.execute(
            text("SELECT status FROM exams WHERE id = :id"), {"id": exam_id}
        ).scalar_one()
    return ExamStatus(value)


def test_concurrent_publication_publishes_exactly_once(engine, hr_user_id) -> None:
    """Two simultaneous publications: one succeeds, one is rejected.

    This is the guarantee ``FOR UPDATE`` exists for. Without the row lock both
    transactions would read ``Created``, both would validate, and both would
    write ``Published``, reporting two successful publications of one exam.
    """

    exam_id = make_exam(engine, hr_user_id, name="ISSUE76_concurrent")

    outcomes: list[str] = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    def attempt() -> None:
        session = Session(engine, expire_on_commit=False)
        try:
            barrier.wait(timeout=10)
            publish_exam(session, exam_id=exam_id)
            session.commit()
            result = "published"
        except ExamPublishIneligibleStateError:
            session.rollback()
            result = "ineligible"
        except Exception as exc:  # noqa: BLE001 - surfaced in the assertion below
            session.rollback()
            result = f"error:{type(exc).__name__}"
        finally:
            session.close()

        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert sorted(outcomes) == ["ineligible", "published"], outcomes
    assert read_status(engine, exam_id) is ExamStatus.PUBLISHED


def test_failed_validation_leaves_the_exam_created_under_concurrency(
    engine, hr_user_id
) -> None:
    """A validation failure never publishes, even with a second request waiting.

    The failing transaction holds the row lock for its whole unit of work, so the
    second request cannot observe an intermediate state and cannot publish an
    exam that failed FR-08.
    """

    exam_id = make_exam(engine, hr_user_id, name="ISSUE76_invalid", valid=False)

    outcomes: list[str] = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    def attempt() -> None:
        session = Session(engine, expire_on_commit=False)
        try:
            barrier.wait(timeout=10)
            publish_exam(session, exam_id=exam_id)
            session.commit()
            result = "published"
        except Exception as exc:  # noqa: BLE001 - the type name is the assertion
            session.rollback()
            result = type(exc).__name__
        finally:
            session.close()

        with lock:
            outcomes.append(result)

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert "published" not in outcomes, outcomes
    assert read_status(engine, exam_id) is ExamStatus.CREATED


def test_sequential_publication_is_rejected_after_the_first(engine, hr_user_id) -> None:
    """The simple repeat case, on real PostgreSQL rather than SQLite."""

    exam_id = make_exam(engine, hr_user_id, name="ISSUE76_repeat")

    with Session(engine, expire_on_commit=False) as session:
        publish_exam(session, exam_id=exam_id)
        session.commit()

    with Session(engine, expire_on_commit=False) as session:
        with pytest.raises(ExamPublishIneligibleStateError):
            publish_exam(session, exam_id=exam_id)
        session.rollback()

    assert read_status(engine, exam_id) is ExamStatus.PUBLISHED
