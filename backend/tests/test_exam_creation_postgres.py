"""PostgreSQL-gated concurrency tests for exam creation (Issue #63).

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE63_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite: SQLite serialises writers, so a threaded race
against SQLite cannot exercise the unique-constraint retry path at all. A green
SQLite suite says nothing about concurrency safety here. Only a real
PostgreSQL server with independent connections can prove that concurrent
creations with the same requested name all persist with distinct names.
"""

import os
import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.exam import Exam
from app.schemas.exam import ExamCreateRequest
from app.services.exam_creation import create_exam

PG_URL_ENV = "ISSUE63_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"disposable PostgreSQL URL not provided in {PG_URL_ENV}",
)

AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)


@pytest.fixture
def engine():
    engine = create_engine(POSTGRES_URL, pool_size=8, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def hr_user_id(engine):
    """Create a disposable HR user and remove it afterwards."""

    username = f"issue63_hr_{os.getpid()}_{threading.get_ident()}"
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM exams WHERE name LIKE :prefix"), {"prefix": "ISSUE63_%"}
        )
        connection.execute(
            text(
                "DELETE FROM exam_templates WHERE name LIKE :prefix"
            ),
            {"prefix": "ISSUE63_TEMPLATE_%"},
        )
        connection.execute(
            text("DELETE FROM users WHERE username = :u"), {"u": username}
        )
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
            connection.execute(
                text("DELETE FROM exams WHERE name LIKE :prefix"), {"prefix": "ISSUE63_%"}
            )
            connection.execute(
                text("DELETE FROM exam_templates WHERE name LIKE :prefix"),
                {"prefix": "ISSUE63_TEMPLATE_%"},
            )
            connection.execute(
                text("DELETE FROM users WHERE username = :u"), {"u": username}
            )


@pytest.fixture
def exam_template_id(engine, hr_user_id):
    with engine.begin() as connection:
        template_id = connection.execute(
            text(
                "INSERT INTO exam_templates (name, created_by_hr_user_id) "
                "VALUES (:name, :owner_id) RETURNING id"
            ),
            {"name": f"ISSUE63_TEMPLATE_{os.getpid()}", "owner_id": hr_user_id},
        ).scalar_one()

    try:
        yield template_id
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM exams WHERE name LIKE :prefix"),
                {"prefix": "ISSUE63_%"},
            )
            connection.execute(
                text("DELETE FROM exam_templates WHERE id = :id"),
                {"id": template_id},
            )


def make_request(name: str, exam_template_id: int) -> ExamCreateRequest:
    return ExamCreateRequest(
        name=name,
        exam_template_id=exam_template_id,
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
    )


def create_in_own_transaction(engine, request: ExamCreateRequest, hr_id: int, barrier) -> dict:
    """Run the service the way a route would: service flushes, route commits."""

    session = Session(engine)
    try:
        barrier.wait(timeout=30)
        exam = create_exam(session, request=request, created_by_hr_user_id=hr_id)
        session.commit()
        return {"name": exam.name, "id": exam.id, "error": None}
    except Exception as error:  # pragma: no cover - diagnostic path
        session.rollback()
        return {"name": None, "id": None, "error": type(error).__name__}
    finally:
        session.close()


def test_concurrent_creations_with_the_same_name_all_get_unique_names(
    engine, hr_user_id, exam_template_id
) -> None:
    """N simultaneous creations of one requested name must not collide."""

    requested = "ISSUE63_RACE"
    workers = 5
    barrier = threading.Barrier(workers)
    results: list[dict] = []
    lock = threading.Lock()

    def worker() -> None:
        outcome = create_in_own_transaction(
            engine,
            make_request(requested, exam_template_id),
            hr_user_id,
            barrier,
        )
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(not thread.is_alive() for thread in threads), "a worker did not finish"
    assert all(result["error"] is None for result in results), results

    names = [result["name"] for result in results]
    assert len(names) == workers
    assert len(set(names)) == workers, f"duplicate names persisted: {names}"

    # Exactly one worker gets the unsuffixed name; the rest get distinct suffixes.
    assert names.count(requested) == 1, names
    suffixes = {name for name in names if name != requested}
    assert len(suffixes) == workers - 1
    assert all(name.startswith(f"{requested} (") for name in suffixes)


def test_concurrent_creations_persist_every_record(engine, hr_user_id, exam_template_id) -> None:
    """No creation is lost: the row count matches the number of successes."""

    requested = "ISSUE63_COUNT"
    workers = 4
    barrier = threading.Barrier(workers)
    results: list[dict] = []
    lock = threading.Lock()

    def worker() -> None:
        outcome = create_in_own_transaction(
            engine,
            make_request(requested, exam_template_id),
            hr_user_id,
            barrier,
        )
        with lock:
            results.append(outcome)

    threads = [threading.Thread(target=worker) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(result["error"] is None for result in results), results

    with engine.connect() as connection:
        persisted = connection.execute(
            text("SELECT COUNT(*) FROM exams WHERE name LIKE :prefix"),
            {"prefix": f"{requested}%"},
        ).scalar_one()

    assert persisted == workers


def test_sequential_creations_produce_the_expected_suffix_sequence(
    engine, hr_user_id, exam_template_id
) -> None:
    """Sanity check on real PostgreSQL: suffixes follow (2), (3), (4)."""

    requested = "ISSUE63_SEQ"
    names = []
    for _ in range(3):
        session = Session(engine)
        try:
            exam = create_exam(
                session,
                request=make_request(requested, exam_template_id),
                created_by_hr_user_id=hr_user_id,
            )
            session.commit()
            names.append(exam.name)
        finally:
            session.close()

    assert names == [requested, f"{requested} (2)", f"{requested} (3)"]


def test_created_status_and_duration_are_persisted_on_postgres(
    engine, hr_user_id, exam_template_id
) -> None:
    session = Session(engine)
    try:
        exam = create_exam(
            session,
            request=make_request("ISSUE63_FIELDS", exam_template_id),
            created_by_hr_user_id=hr_user_id,
        )
        session.commit()
        exam_id = exam.id
    finally:
        session.close()

    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT status, duration_minutes, available_from, available_until "
                "FROM exams WHERE id = :id"
            ),
            {"id": exam_id},
        ).one()

    assert row.status == "Created"
    assert row.duration_minutes == 25
    # PostgreSQL keeps the offset, so the stored value is timezone-aware.
    assert row.available_from == AVAILABLE_FROM
    assert row.available_until == AVAILABLE_UNTIL
