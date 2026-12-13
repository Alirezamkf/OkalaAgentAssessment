"""Tests for the Issue #63 exam creation service.

The service owns persistence, not the transaction: it flushes and returns the
ORM object, and the caller commits. These tests exercise that contract against a
real SQLAlchemy session and real column constraints, so the flush behaviour and
the rollback behaviour are actually observed rather than simulated.

No files are created: every test builds an in-memory SQLite database.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus
from app.schemas.exam import ExamCreateRequest
from app.services.exam_creation import create_exam
from app.services.exam_name import ExamNameConflictError

TEHRAN = timezone(timedelta(hours=3, minutes=30))
AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)

# Mirrors the constraints the alembic migration puts on ``exams``: the name
# UNIQUE constraint, the duration range, the availability ordering, and the
# foreign key to users.
SCHEMA_DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, "
    "first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, "
    "position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, description TEXT, "
    "created_by_hr_user_id INTEGER NOT NULL, created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
    "name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, "
    "available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
)


@pytest.fixture
def engine():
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
        connection.exec_driver_sql(
            "INSERT INTO exam_templates (id, name, created_by_hr_user_id) "
            "VALUES (1, 'Template', 1)"
        )

    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(engine):
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()


def make_request(**overrides) -> ExamCreateRequest:
    data = {
        "name": "20261201",
        "exam_template_id": 1,
        "duration_minutes": 25,
        "available_from": AVAILABLE_FROM,
        "available_until": AVAILABLE_UNTIL,
    }
    data.update(overrides)
    return ExamCreateRequest(**data)


# --- Successful creation ---------------------------------------------------


def test_creates_one_exam_with_the_default_duration(db: Session) -> None:
    request = ExamCreateRequest(
        name="20261201",
        exam_template_id=1,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
    )

    exam = create_exam(db, request=request, created_by_hr_user_id=1)
    db.commit()

    assert exam.duration_minutes == 25
    assert exam.exam_template_id == 1
    assert db.query(Exam).count() == 1


@pytest.mark.parametrize("minutes", list(range(20, 26)))
def test_persists_every_permitted_duration(db: Session, minutes: int) -> None:
    exam = create_exam(
        db,
        request=make_request(duration_minutes=minutes),
        created_by_hr_user_id=1,
    )
    db.commit()

    assert exam.duration_minutes == minutes
    assert db.get(Exam, exam.id).duration_minutes == minutes


def test_initial_status_is_created(db: Session) -> None:
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)
    db.commit()

    assert exam.status is ExamStatus.CREATED
    assert db.get(Exam, exam.id).status is ExamStatus.CREATED


def test_status_is_created_even_before_any_refresh(db: Session) -> None:
    # The service sets the status explicitly, so the in-memory object is
    # correct without relying on a database round trip.
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)

    assert exam.status is ExamStatus.CREATED


def test_persists_both_availability_timestamps(db: Session, engine) -> None:
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)
    db.commit()

    # Read through a fresh session so the assertion reflects stored state rather
    # than the identity map. SQLite has no timezone-aware storage type, so the
    # stored values come back naive; the wall-clock values are what is asserted.
    with Session(engine) as reader:
        persisted = reader.get(Exam, exam.id)
        assert persisted.available_from.replace(tzinfo=timezone.utc) == AVAILABLE_FROM
        assert persisted.available_until.replace(tzinfo=timezone.utc) == AVAILABLE_UNTIL


def test_preserves_the_supplied_timezone_offset(db: Session) -> None:
    tehran_from = datetime(2026, 12, 1, 9, 0, tzinfo=TEHRAN)
    tehran_until = datetime(2026, 12, 1, 17, 0, tzinfo=TEHRAN)

    exam = create_exam(
        db,
        request=make_request(available_from=tehran_from, available_until=tehran_until),
        created_by_hr_user_id=1,
    )

    # Asserted on the flushed object. SQLite has no timezone-aware storage type
    # and returns naive datetimes, so a round-trip assertion here would test the
    # driver rather than the service. The service must not rewrite the offset to
    # UTC or to a fixed Tehran zone before persisting.
    assert exam.available_from.utcoffset() == timedelta(hours=3, minutes=30)
    assert exam.available_until.utcoffset() == timedelta(hours=3, minutes=30)
    assert exam.available_from == tehran_from
    assert exam.available_until == tehran_until


def test_persists_the_required_creator_id(db: Session) -> None:
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)
    db.commit()

    assert exam.created_by_hr_user_id == 1
    assert db.get(Exam, exam.id).created_by_hr_user_id == 1


def test_generated_id_is_present_after_flush(db: Session) -> None:
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)

    # No commit yet: the flush is what makes the primary key available.
    assert exam.id is not None
    assert isinstance(exam.id, int)


def test_returned_object_matches_the_persisted_record(db: Session) -> None:
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)
    db.commit()

    persisted = db.get(Exam, exam.id)
    assert exam.id == persisted.id
    assert exam.name == persisted.name
    assert exam.duration_minutes == persisted.duration_minutes
    assert exam.available_from == persisted.available_from
    assert exam.available_until == persisted.available_until
    assert exam.status == persisted.status
    assert exam.created_by_hr_user_id == persisted.created_by_hr_user_id
    assert exam.exam_template_id == persisted.exam_template_id


# --- Name allocation ------------------------------------------------------


def test_first_available_name_is_stored_unchanged(db: Session) -> None:
    exam = create_exam(db, request=make_request(name="20261201"), created_by_hr_user_id=1)
    db.commit()

    assert exam.name == "20261201"


def test_existing_name_produces_the_second_suffix(db: Session) -> None:
    first = create_exam(db, request=make_request(name="20261201"), created_by_hr_user_id=1)
    db.commit()

    second = create_exam(db, request=make_request(name="20261201"), created_by_hr_user_id=1)
    db.commit()

    assert first.name == "20261201"
    assert second.name == "20261201 (2)"


def test_existing_names_produce_sequential_suffixes(db: Session) -> None:
    names = []
    for _ in range(4):
        exam = create_exam(db, request=make_request(name="20261201"), created_by_hr_user_id=1)
        db.commit()
        names.append(exam.name)

    assert names == ["20261201", "20261201 (2)", "20261201 (3)", "20261201 (4)"]


def test_requested_name_is_normalized_before_allocation(db: Session) -> None:
    exam = create_exam(
        db,
        request=make_request(name="  Internship   Exam  "),
        created_by_hr_user_id=1,
    )
    db.commit()

    assert exam.name == "Internship Exam"


def test_conflicting_names_are_retried_and_raise_the_established_exception(db: Session) -> None:
    create_exam(db, request=make_request(name="20261201"), created_by_hr_user_id=1)
    db.commit()

    # A factory that always reuses the taken name forces the conflict path.
    from app.services.exam_name import create_exam_with_unique_name

    def always_conflicting(name: str) -> Exam:
        return Exam(
            name="20261201",
            duration_minutes=25,
            available_from=AVAILABLE_FROM,
            available_until=AVAILABLE_UNTIL,
            created_by_hr_user_id=1,
        )

    with pytest.raises(ExamNameConflictError):
        create_exam_with_unique_name(db, "20261201", always_conflicting, max_retries=2)


# --- Transaction ownership ------------------------------------------------


def test_service_does_not_commit(db: Session, monkeypatch) -> None:
    """The service must never call ``Session.commit``.

    This is asserted directly rather than by rolling back afterwards: the name
    allocator flushes inside a savepoint, and on SQLite releasing a savepoint
    commits it, so a post-hoc rollback cannot distinguish "the service
    committed" from "the driver did". The ownership contract is about who calls
    ``commit``, so that is what is checked.
    """

    commits: list[int] = []

    def record_commit(self) -> None:  # pragma: no cover - only fires on a bug
        commits.append(1)
        raise AssertionError("create_exam must not commit; the route owns commit")

    monkeypatch.setattr(Session, "commit", record_commit)

    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)

    assert commits == []
    assert exam.id is not None


def test_service_flushes_so_constraints_are_evaluated(db: Session) -> None:
    # A duration outside 20-25 cannot reach the service through the schema, so
    # the CHECK constraint is exercised directly to prove the flush happens.
    from app.services.exam_name import create_exam_with_unique_name

    def bad_duration(name: str) -> Exam:
        return Exam(
            name=name,
            duration_minutes=99,
            available_from=AVAILABLE_FROM,
            available_until=AVAILABLE_UNTIL,
            created_by_hr_user_id=1,
        )

    with pytest.raises(IntegrityError):
        create_exam_with_unique_name(db, "20261201", bad_duration)


# --- Failure handling -----------------------------------------------------


def test_unknown_creator_rolls_back_and_propagates(db: Session) -> None:
    with pytest.raises(IntegrityError):
        create_exam(db, request=make_request(), created_by_hr_user_id=999)

    # Nothing was left behind and the session is usable again.
    assert db.query(Exam).count() == 0


def test_unknown_template_is_rejected_without_creating_an_exam(db: Session) -> None:
    from app.services.exam_creation import ExamTemplateNotFoundError

    with pytest.raises(ExamTemplateNotFoundError):
        create_exam(
            db,
            request=make_request(exam_template_id=999),
            created_by_hr_user_id=1,
        )

    assert db.query(Exam).count() == 0


def test_failed_creation_leaves_no_pending_object(db: Session) -> None:
    with pytest.raises(IntegrityError):
        create_exam(db, request=make_request(), created_by_hr_user_id=999)

    assert len(db.new) == 0


def test_session_is_usable_after_a_failed_creation(db: Session) -> None:
    with pytest.raises(IntegrityError):
        create_exam(db, request=make_request(), created_by_hr_user_id=999)

    # A subsequent successful creation proves the rollback left the session in
    # a working state rather than a pending-rollback one.
    exam = create_exam(db, request=make_request(), created_by_hr_user_id=1)
    db.commit()

    assert exam.id is not None
    assert db.query(Exam).count() == 1


def test_unrelated_integrity_error_propagates(db: Session) -> None:
    from app.services.exam_name import create_exam_with_unique_name

    def bad_window(name: str) -> Exam:
        # Violates the availability ordering CHECK, not the name UNIQUE.
        return Exam(
            name=name,
            duration_minutes=25,
            available_from=AVAILABLE_UNTIL,
            available_until=AVAILABLE_FROM,
            created_by_hr_user_id=1,
        )

    with pytest.raises(IntegrityError):
        create_exam_with_unique_name(db, "20261201", bad_window)


# --- Schema owns validation ----------------------------------------------


@pytest.mark.parametrize("minutes", [19, 26])
def test_schema_rejects_out_of_range_durations(minutes: int) -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        make_request(duration_minutes=minutes)


def test_schema_rejects_reversed_availability_window() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        make_request(available_from=AVAILABLE_UNTIL, available_until=AVAILABLE_FROM)
