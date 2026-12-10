"""Read-only service tests for the HR exam listing."""

import os
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.services.exam_listing import ExamListingItem, list_hr_exams  # noqa: E402


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE exams ("
            "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, "
            "exam_template_id INTEGER NULL, status VARCHAR(16) NOT NULL, "
            "duration_minutes INTEGER NOT NULL, available_from DATETIME NOT NULL, "
            "available_until DATETIME NOT NULL, created_by_hr_user_id INTEGER NOT NULL)"
        )
    session = Session(engine, expire_on_commit=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def seed_exam(db, *, exam_id, name, status):
    db.execute(
        text(
            "INSERT INTO exams "
            "(id, name, exam_template_id, status, duration_minutes, available_from, "
            "available_until, created_by_hr_user_id) "
            "VALUES (:id, :name, NULL, :status, :duration, :start, :end, 1)"
        ),
        {
            "id": exam_id,
            "name": name,
            "status": status.value,
            "duration": 25,
            "start": "2026-01-01 09:00:00",
            "end": "2026-01-01 10:00:00",
        },
    )


def test_listing_returns_supported_statuses_in_stable_order_with_existing_fields(db):
    seed_exam(db, exam_id=30, name="Cancelled exam", status=ExamStatus.CANCELLED)
    seed_exam(db, exam_id=10, name="Created exam", status=ExamStatus.CREATED)
    seed_exam(db, exam_id=20, name="Published exam", status=ExamStatus.PUBLISHED)
    db.commit()

    result = list_hr_exams(db)

    assert result == [
        ExamListingItem(
            id=10,
            name="Created exam",
            status=ExamStatus.CREATED,
            duration_minutes=25,
            available_from=datetime(2026, 1, 1, 9),
            available_until=datetime(2026, 1, 1, 10),
        ),
        ExamListingItem(
            id=20,
            name="Published exam",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=datetime(2026, 1, 1, 9),
            available_until=datetime(2026, 1, 1, 10),
        ),
        ExamListingItem(
            id=30,
            name="Cancelled exam",
            status=ExamStatus.CANCELLED,
            duration_minutes=25,
            available_from=datetime(2026, 1, 1, 9),
            available_until=datetime(2026, 1, 1, 10),
        ),
    ]


def test_listing_returns_empty_when_no_exams_exist(db):
    assert list_hr_exams(db) == []


def test_listing_projects_allowlisted_fields_and_does_not_flush_or_write(db):
    seed_exam(db, exam_id=7, name="Publicly named exam", status=ExamStatus.PUBLISHED)
    db.commit()

    statements = []
    writes = []
    flushes = []
    commits = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())
        if statement.lstrip().split(None, 1)[0].lower() != "select":
            writes.append(statement)

    @event.listens_for(db, "before_flush")
    def capture_flush(session, flush_context, instances):
        flushes.append(True)

    @event.listens_for(db, "before_commit")
    def capture_commit(session):
        commits.append(True)

    pending = Exam(
        id=8,
        name="Pending exam",
        status=ExamStatus.CREATED,
        duration_minutes=25,
        available_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        available_until=datetime(2026, 1, 2, tzinfo=timezone.utc),
        created_by_hr_user_id=1,
    )
    db.add(pending)

    result = list_hr_exams(db)

    assert len(result) == 1
    assert set(result[0].__dataclass_fields__) == {
        "id",
        "name",
        "status",
        "duration_minutes",
        "available_from",
        "available_until",
    }
    assert writes == []
    assert flushes == []
    assert commits == []
    assert pending in db.new
    read_sql = " ".join(statements)
    assert "from exams" in read_sql
    assert "exam_questions" not in read_sql
    assert "exam_template_questions" not in read_sql
    assert "candidate_answers" not in read_sql
    assert "exam_invitations" not in read_sql
