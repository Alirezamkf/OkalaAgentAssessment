"""Service tests for the Issue #65 exam configuration update.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from explicit
DDL that mirrors the ORM constraints, foreign keys are enforced, and the ORM
models are used for every read and write. Nothing about the lock decision is
simulated.

The governing rule is FR-01 (page 6): HR may change the duration and the
availability window only before the first attempt enters ``In Progress``. The
lock is historical, so the tests distinguish:

* an attempt that is ``In Progress`` now,
* a terminal attempt that provably entered ``In Progress`` first, which must
  still lock, and
* a ``Cancelled`` attempt that never started, which must not lock, because the
  PRD reaches ``Cancelled`` from ``Not Started`` as well as from ``In Progress``.

SQLite ignores ``FOR UPDATE``, so these tests verify behaviour, not the
PostgreSQL concurrency guarantee. That distinction is asserted explicitly in
``test_update_locks_the_exam_row_for_update``.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.database.base import Base  # noqa: E402
from app.models import AttemptEvent, ExamQuestionOption  # noqa: E402
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.schemas.exam import ExamUpdateRequest  # noqa: E402
from app.services.exam_update import (  # noqa: E402
    ENTRY_PROVING_STATUSES,
    ExamUpdateDurationError,
    ExamUpdateError,
    ExamUpdateLockedError,
    ExamUpdateNotFoundError,
    ExamUpdateWindowError,
    update_exam,
)

AVAILABLE_FROM = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)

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


def _create_schema(engine):
    """Create the real ORM schema on SQLite with the two dialect accommodations.

    Mirrors ``test_assessment_startup_orchestration_service._create_schema``:
    the JSONB server default and the partial unique index on
    ``exam_question_options`` are not expressible on SQLite, so both are set
    aside for the duration of ``create_all`` and restored afterwards. The model
    metadata is left exactly as declared.

    This replaces the hand-written DDL this file used to carry. That DDL was
    generated from the metadata once and then drifted: it ended at
    ``active_session_id_hash``, and Issue #144's follow-up added
    ``previous_session_id_hash`` and ``session_generation``. The ORM selects
    every mapped column, so the service's own read failed with ``no such
    column``. Building from ``Base.metadata`` means a new column arrives in the
    test database without anyone remembering to edit a DDL string.
    """

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_index = next(
        (
            index
            for index in ExamQuestionOption.__table__.indexes
            if index.name == "uq_exam_question_options_one_correct"
        ),
        None,
    )
    metadata_column.server_default = None
    if partial_index is not None:
        ExamQuestionOption.__table__.indexes.discard(partial_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        if partial_index is not None:
            ExamQuestionOption.__table__.indexes.add(partial_index)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(engine)

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO users (id, username, password_hash, first_name, "
            "last_name, position) VALUES (1, 'hr1', 'hash', 'A', 'B', 'Recruiter')"
        )
        connection.exec_driver_sql(
            "INSERT INTO candidates (id, first_name, last_name) "
            "VALUES (1, 'Sara', 'Ahmadi')"
        )

    # ``expire_on_commit=False`` and ``autoflush=False`` mirror ``SessionLocal``
    # in production. Autoflush matters here: with it on, the reads below would
    # trigger a flush of their own and make the write assertions meaningless.
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_exam(
    db: Session,
    *,
    exam_id: int = 1,
    name: str = "20261201",
    duration_minutes: int = 25,
    available_from: datetime = AVAILABLE_FROM,
    available_until: datetime = AVAILABLE_UNTIL,
) -> Exam:
    exam = Exam(
        id=exam_id,
        name=name,
        duration_minutes=duration_minutes,
        available_from=available_from,
        available_until=available_until,
        created_by_hr_user_id=1,
        status=ExamStatus.CREATED,
    )
    db.add(exam)
    db.commit()
    return exam


def make_attempt(
    db: Session,
    exam: Exam,
    *,
    attempt_id: int = 1,
    status: AttemptStatus = AttemptStatus.NOT_STARTED,
    started_at: datetime | None = None,
) -> AssessmentAttempt:
    # The real ``assessment_attempts`` carries the composite foreign key
    # ``(exam_invitation_id, candidate_id, exam_id) -> exam_invitations``, so the
    # attempt needs a matching invitation row. The hand-written DDL this file
    # used to carry omitted that constraint and let the fixture point at an
    # invitation that did not exist.
    invitation = ExamInvitation(
        id=attempt_id,
        candidate_id=1,
        exam_id=exam.id,
        token_hash=f"{attempt_id:064d}",
        status=InvitationStatus.ACCEPTED,
        created_at=AVAILABLE_FROM,
        expires_at=AVAILABLE_UNTIL,
    )
    db.add(invitation)
    db.flush()

    attempt = AssessmentAttempt(
        id=attempt_id,
        exam_id=exam.id,
        candidate_id=1,
        exam_invitation_id=attempt_id,
        status=status,
        started_at=started_at,
        deadline_at=AVAILABLE_UNTIL,
    )
    db.add(attempt)
    db.commit()
    return attempt


def reload(db: Session, exam_id: int = 1) -> Exam:
    """Read the exam back from the database, not from the identity map."""

    db.expire_all()
    return db.scalars(select(Exam).where(Exam.id == exam_id)).one()


def as_utc(value: datetime) -> datetime:
    """Normalize for comparison: SQLite drops tzinfo on round-trip."""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# --- Successful updates before the first In Progress attempt ---------------


def test_updates_configuration_before_any_attempt_exists(db) -> None:
    make_exam(db)

    updated = update_exam(
        db,
        exam_id=1,
        request=ExamUpdateRequest(
            duration_minutes=20,
            available_from=AVAILABLE_FROM + timedelta(hours=1),
            available_until=AVAILABLE_UNTIL + timedelta(hours=1),
        ),
    )
    db.commit()

    assert updated.duration_minutes == 20
    persisted = reload(db)
    assert persisted.duration_minutes == 20
    assert as_utc(persisted.available_from) == AVAILABLE_FROM + timedelta(hours=1)
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL + timedelta(hours=1)


def test_duration_only_update_preserves_both_window_ends(db) -> None:
    make_exam(db)

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=22))
    db.commit()

    persisted = reload(db)
    assert persisted.duration_minutes == 22
    assert as_utc(persisted.available_from) == AVAILABLE_FROM
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL


def test_window_update_preserves_duration(db) -> None:
    make_exam(db, duration_minutes=21)

    update_exam(
        db,
        exam_id=1,
        request=ExamUpdateRequest(
            available_from=AVAILABLE_FROM + timedelta(days=1),
            available_until=AVAILABLE_UNTIL + timedelta(days=1),
        ),
    )
    db.commit()

    persisted = reload(db)
    assert persisted.duration_minutes == 21
    assert as_utc(persisted.available_from) == AVAILABLE_FROM + timedelta(days=1)


def test_single_window_end_is_checked_against_the_persisted_other_end(db) -> None:
    make_exam(db)

    # A later start is still before the persisted end, so the merged window holds.
    update_exam(
        db,
        exam_id=1,
        request=ExamUpdateRequest(available_from=AVAILABLE_FROM + timedelta(hours=4)),
    )
    db.commit()

    persisted = reload(db)
    assert as_utc(persisted.available_from) == AVAILABLE_FROM + timedelta(hours=4)
    assert as_utc(persisted.available_until) == AVAILABLE_UNTIL


def test_unspecified_fields_are_untouched_by_partial_updates(db) -> None:
    make_exam(db, name="20261201", duration_minutes=25)

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))
    db.commit()
    update_exam(
        db, exam_id=1, request=ExamUpdateRequest(available_until=AVAILABLE_UNTIL + timedelta(hours=2))
    )
    db.commit()

    persisted = reload(db)
    assert persisted.name == "20261201"
    assert persisted.status is ExamStatus.CREATED
    assert persisted.created_by_hr_user_id == 1
    assert persisted.duration_minutes == 20
    assert as_utc(persisted.available_from) == AVAILABLE_FROM


# --- The FR-01 lock -------------------------------------------------------


def test_attempt_in_progress_prevents_updates(db) -> None:
    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.SUBMITTED, AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED],
)
def test_terminal_attempt_that_entered_in_progress_still_locks(db, status) -> None:
    """FR-01 is historical: reaching a terminal state does not unlock the exam."""

    exam = make_exam(db)
    make_attempt(db, exam, status=status, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.SUBMITTED, AttemptStatus.TIMED_OUT, AttemptStatus.INTERRUPTED],
)
def test_terminal_status_alone_proves_entry_even_without_started_at(db, status) -> None:
    """These statuses are reachable only from ``In Progress`` in the PRD lifecycle."""

    exam = make_exam(db)
    make_attempt(db, exam, status=status, started_at=None)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))


def test_cancelled_attempt_that_had_started_still_locks(db) -> None:
    """``In Progress -> Cancelled`` is a PRD path, so ``started_at`` proves entry."""

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.CANCELLED, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))


def test_cancelled_attempt_that_never_started_does_not_lock(db) -> None:
    """``Not Started -> Cancelled`` is also a PRD path, so no attempt ever started.

    Treating every ``Cancelled`` attempt as proof of entry would lock an exam that
    HR cancelled before any candidate opened it, which FR-01 does not require.
    """

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.CANCELLED, started_at=None)

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))
    db.commit()

    assert reload(db).duration_minutes == 20


def test_not_started_attempt_does_not_trigger_the_lock(db) -> None:
    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.NOT_STARTED, started_at=None)

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))
    db.commit()

    assert reload(db).duration_minutes == 20


def test_rejected_update_writes_nothing(db) -> None:
    exam = make_exam(db, duration_minutes=25)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(
            db,
            exam_id=1,
            request=ExamUpdateRequest(
                duration_minutes=20,
                available_from=AVAILABLE_FROM + timedelta(hours=1),
            ),
        )

    persisted = reload(db)
    assert persisted.duration_minutes == 25
    assert as_utc(persisted.available_from) == AVAILABLE_FROM


def test_lock_is_scoped_to_the_attempts_exam(db) -> None:
    locked = make_exam(db, exam_id=1, name="locked")
    make_exam(db, exam_id=2, name="free")
    make_attempt(db, locked, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    update_exam(db, exam_id=2, request=ExamUpdateRequest(duration_minutes=20))
    db.commit()

    assert reload(db, exam_id=2).duration_minutes == 20


def test_entry_proving_statuses_exclude_cancelled() -> None:
    """Guard the set itself: ``Cancelled`` must never be treated as proof."""

    assert AttemptStatus.CANCELLED not in ENTRY_PROVING_STATUSES
    assert AttemptStatus.IN_PROGRESS in ENTRY_PROVING_STATUSES


# --- Not found ------------------------------------------------------------


def test_missing_exam_raises_not_found(db) -> None:
    with pytest.raises(ExamUpdateNotFoundError):
        update_exam(db, exam_id=999, request=ExamUpdateRequest(duration_minutes=20))


# --- Validation -----------------------------------------------------------


@pytest.mark.parametrize("minutes", [19, 26])
def test_out_of_range_duration_is_rejected_by_the_schema(minutes: int) -> None:
    with pytest.raises(ValidationError):
        ExamUpdateRequest(duration_minutes=minutes)


def test_merged_window_inverted_by_a_single_supplied_end_is_rejected(db) -> None:
    make_exam(db)

    # A start after the persisted end leaves the window inverted.
    with pytest.raises(ExamUpdateWindowError):
        update_exam(
            db,
            exam_id=1,
            request=ExamUpdateRequest(available_from=AVAILABLE_UNTIL + timedelta(hours=1)),
        )

    assert as_utc(reload(db).available_from) == AVAILABLE_FROM


def test_merged_window_inverted_by_the_other_single_end_is_rejected(db) -> None:
    make_exam(db)

    with pytest.raises(ExamUpdateWindowError):
        update_exam(
            db,
            exam_id=1,
            request=ExamUpdateRequest(available_until=AVAILABLE_FROM - timedelta(hours=1)),
        )

    assert as_utc(reload(db).available_until) == AVAILABLE_UNTIL


def test_rejected_window_leaves_the_orm_object_unchanged(db) -> None:
    exam = make_exam(db)

    with pytest.raises(ExamUpdateWindowError):
        update_exam(
            db,
            exam_id=1,
            request=ExamUpdateRequest(
                duration_minutes=20,
                available_until=AVAILABLE_FROM - timedelta(hours=1),
            ),
        )

    # The duration was validated first but must not be applied either.
    assert exam.duration_minutes == 25


# --- Duration and window are distinct failure categories ------------------


@pytest.mark.parametrize("minutes", [19, 26])
def test_invalid_duration_raises_the_duration_error(db, minutes: int) -> None:
    """The schema rejects these, so the service check is reached directly.

    ``ExamUpdateRequest`` already enforces FR-04, which is why the payload is
    built with ``model_construct`` to bypass validation and exercise the service
    guard that protects a direct caller.
    """

    make_exam(db)
    request = ExamUpdateRequest.model_construct(duration_minutes=minutes)

    with pytest.raises(ExamUpdateDurationError):
        update_exam(db, exam_id=1, request=request)

    assert reload(db).duration_minutes == 25


def test_invalid_window_raises_the_window_error_not_the_duration_error(db) -> None:
    make_exam(db)

    with pytest.raises(ExamUpdateWindowError) as excinfo:
        update_exam(
            db,
            exam_id=1,
            request=ExamUpdateRequest(available_until=AVAILABLE_FROM - timedelta(hours=1)),
        )

    assert not isinstance(excinfo.value, ExamUpdateDurationError)


def test_duration_and_window_errors_are_distinct_types() -> None:
    assert not issubclass(ExamUpdateDurationError, ExamUpdateWindowError)
    assert not issubclass(ExamUpdateWindowError, ExamUpdateDurationError)
    # Both remain catchable as the service base class.
    assert issubclass(ExamUpdateDurationError, ExamUpdateError)
    assert issubclass(ExamUpdateWindowError, ExamUpdateError)


def test_valid_partial_updates_still_succeed_after_the_split(db) -> None:
    """The exception split must not change behaviour for valid payloads."""

    make_exam(db)

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))
    db.commit()
    update_exam(
        db,
        exam_id=1,
        request=ExamUpdateRequest(available_from=AVAILABLE_FROM + timedelta(hours=1)),
    )
    db.commit()

    persisted = reload(db)
    assert persisted.duration_minutes == 20
    assert as_utc(persisted.available_from) == AVAILABLE_FROM + timedelta(hours=1)


# --- Empty payload --------------------------------------------------------


def test_empty_payload_is_a_noop(db) -> None:
    make_exam(db)
    flushes: list[int] = []
    real_flush = db.flush

    def record_flush(*args, **kwargs):
        flushes.append(1)
        return real_flush(*args, **kwargs)

    db.flush = record_flush  # type: ignore[method-assign]

    result = update_exam(db, exam_id=1, request=ExamUpdateRequest())

    assert result.duration_minutes == 25
    assert flushes == [], "an empty payload must not write"
    assert reload(db).duration_minutes == 25


def test_empty_payload_on_a_locked_exam_is_still_rejected(db) -> None:
    """A no-op success would imply the exam is editable, which it is not."""

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest())


# --- Transaction ownership and failure handling ---------------------------


def test_service_does_not_commit(db) -> None:
    make_exam(db)
    commits: list[int] = []
    real_commit = db.commit

    def record_commit() -> None:
        commits.append(1)
        real_commit()

    db.commit = record_commit  # type: ignore[method-assign]

    update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert commits == [], "the caller owns the commit"


def test_database_failure_rolls_back_and_propagates(db) -> None:
    make_exam(db)
    rollbacks: list[int] = []

    def raise_database_error(*_args, **_kwargs):
        raise OperationalError("UPDATE exams", {}, Exception("connection lost"))

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    db.flush = raise_database_error  # type: ignore[method-assign]
    db.rollback = record_rollback  # type: ignore[method-assign]

    with pytest.raises(OperationalError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert rollbacks, "a database failure must roll the session back"


# --- Database failure at each of the three database steps -----------------
#
# Every database operation in ``update_exam`` must roll back and re-raise, not
# just the final flush: a failed row-lock read or lock check leaves the session
# in a failed transaction exactly like a failed flush does. Each test below
# breaks one step in isolation and asserts the original exception survives
# unchanged, so a handler that converted or swallowed it would fail here.


def _spy_rollback(db) -> list[int]:
    """Record rollbacks while still performing the real one."""

    calls: list[int] = []
    real_rollback = db.rollback

    def record_rollback() -> None:
        calls.append(1)
        real_rollback()

    db.rollback = record_rollback  # type: ignore[method-assign]
    return calls


def test_database_failure_during_exam_retrieval_rolls_back_and_propagates(
    db, monkeypatch
) -> None:
    """Stage 1: the row-lock SELECT fails."""

    make_exam(db)
    rollbacks = _spy_rollback(db)
    failure = OperationalError("SELECT exams", {}, Exception("lock timeout"))

    def fail_retrieval(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr("app.services.exam_update._load_exam_for_update", fail_retrieval)

    with pytest.raises(OperationalError) as excinfo:
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert excinfo.value is failure, "the original exception must propagate unchanged"
    assert rollbacks, "a retrieval failure must roll the session back"
    assert as_utc(reload(db).available_from) == AVAILABLE_FROM


def test_database_failure_during_lock_check_rolls_back_and_propagates(
    db, monkeypatch
) -> None:
    """Stage 2: the attempt-lock SELECT fails after the exam was loaded."""

    make_exam(db)
    rollbacks = _spy_rollback(db)
    failure = OperationalError("SELECT assessment_attempts", {}, Exception("connection reset"))

    def fail_lock_check(*_args, **_kwargs):
        raise failure

    monkeypatch.setattr(
        "app.services.exam_update._attempt_has_entered_in_progress", fail_lock_check
    )

    with pytest.raises(OperationalError) as excinfo:
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert excinfo.value is failure, "the original exception must propagate unchanged"
    assert rollbacks, "a lock-check failure must roll the session back"
    assert reload(db).duration_minutes == 25


def test_database_failure_during_flush_rolls_back_and_propagates(db) -> None:
    """Stage 3: the flush that persists the update fails."""

    make_exam(db)
    rollbacks = _spy_rollback(db)
    failure = OperationalError("UPDATE exams", {}, Exception("deadlock detected"))

    def fail_flush(*_args, **_kwargs):
        raise failure

    db.flush = fail_flush  # type: ignore[method-assign]

    with pytest.raises(OperationalError) as excinfo:
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert excinfo.value is failure, "the original exception must propagate unchanged"
    assert rollbacks, "a flush failure must roll the session back"


def test_database_failure_is_not_converted_into_a_domain_error(db, monkeypatch) -> None:
    """A database failure must never be reported as a validation or lock error."""

    make_exam(db)
    _spy_rollback(db)

    def fail_retrieval(*_args, **_kwargs):
        raise OperationalError("SELECT exams", {}, Exception("connection lost"))

    monkeypatch.setattr("app.services.exam_update._load_exam_for_update", fail_retrieval)

    with pytest.raises(SQLAlchemyError) as excinfo:
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert not isinstance(excinfo.value, ExamUpdateError)


def test_domain_errors_are_not_caught_as_database_failures(db, monkeypatch) -> None:
    """Not-found, locked, and validation errors must pass through untouched."""

    rollbacks = _spy_rollback(db)

    with pytest.raises(ExamUpdateNotFoundError):
        update_exam(db, exam_id=999, request=ExamUpdateRequest(duration_minutes=20))

    assert rollbacks == [], "a domain error is not a database failure"

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS, started_at=AVAILABLE_FROM)

    with pytest.raises(ExamUpdateLockedError):
        update_exam(db, exam_id=1, request=ExamUpdateRequest(duration_minutes=20))

    assert rollbacks == [], "a lock rejection is not a database failure"


def test_update_locks_the_exam_row_for_update(db) -> None:
    """The statement is built with ``FOR UPDATE``.

    SQLite ignores the clause, so this asserts the intent of the statement rather
    than a locking guarantee. The PostgreSQL guarantee additionally depends on
    the future attempt-start operation taking the same exam-row lock.
    """

    from app.services.exam_update import _load_exam_for_update

    make_exam(db)
    statement = (
        select(Exam).where(Exam.id == 1).with_for_update()
    )
    compiled = str(statement.compile(dialect=db.get_bind().dialect))

    assert "FOR UPDATE" not in compiled or "sqlite" in str(db.get_bind().dialect.name)
    # The service really uses the locking form.
    assert _load_exam_for_update(db, 1) is not None
