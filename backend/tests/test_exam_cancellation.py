"""Service tests for the Issue #154 exam cancellation service.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from the real
ORM metadata, foreign keys are enforced, and the ORM models are used for every
read and write. Nothing about the cancellation decision is simulated.

Why the schema comes from the models
------------------------------------
This file used to carry hand-written DDL, for the reason recorded in
``test_exam_publication.py``: the production schema enforces "at most one correct
option per question" with a **partial** unique index, and SQLite compiles that
index without its ``WHERE`` clause, turning it into a full unique index on
``exam_question_id`` that would reject every question's second option.

That obstacle is handled by ``_create_schema`` below, which sets the partial
index aside for the duration of ``create_all`` and restores it afterwards -- the
same accommodation ``test_assessment_startup_orchestration_service`` and the HR
decision suites make. The hand-written copy is gone because it drifted: it ended
at ``active_session_id_hash``, and Issue #144's follow-up added
``previous_session_id_hash`` and ``session_generation``. The ORM selects every
mapped column, so the service's own read failed with ``no such column``. Building
from ``Base.metadata`` means a new column arrives in the test database without
anyone remembering to edit a DDL string.

What these tests do and do not prove
------------------------------------
SQLite ignores ``FOR UPDATE``, so this file verifies behaviour, not the
PostgreSQL locking guarantee. ``test_cancel_locks_the_exam_row_for_update`` and
``test_cancel_locks_each_attempt_row_for_update`` assert the statements are built
in the locking form, and ``test_cancel_re_reads_attempt_status_after_locking``
shows the re-read is what decides the write.

**No test in this repository proves PostgreSQL row-lock serialization for
cancellation.** There is no ``test_exam_cancellation_postgres.py`` and none is
claimed: every test here runs on SQLite in memory, where ``FOR UPDATE`` is a
no-op and two sessions cannot block each other on a row lock. The serialization
argument rests on the statement being built in the locking form, on the lock
order, and on the re-read after locking -- not on an observed contention
experiment. Proving it would need a real server, a second connection, and a
blocked transaction, which this suite deliberately does not do.

The same caution applies to the two tests that change an attempt to ``Timed Out``
partway through a call. They run that ``UPDATE`` through the **same** Session, in
the same transaction, so it is not an independent worker and not a committed
write from another connection. What they verify is refresh behaviour: that the
service's locked read reflects the current state rather than a stale identity-map
copy, and that it does not act on the status from its earlier advisory read.

The rollback tests are the other thing worth naming. ``cancel_exam`` flushes
inside its loop, so a failure partway through has already written rows to the
transaction. Those tests assert the *committed* state after a rollback, which is
the only claim that matters: a flush that is later rolled back changed nothing.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import IntegrityError, PendingRollbackError, SQLAlchemyError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.sqltypes import BigInteger

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.database.base import Base  # noqa: E402
from app.models import AttemptEvent  # noqa: E402
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.schemas.invitation_validation import InvitationValidationOutcome  # noqa: E402
from app.services.exam_cancellation import (  # noqa: E402
    CANCELLABLE_ATTEMPT_STATUSES,
    ExamCancellationNotFoundError,
    ExamCancellationRecordingFinalizationError,
    cancel_exam,
)
from app.services.candidate_recording_media import (  # noqa: E402
    persist_chunk,
    recording_root,
)
from app.services.recording_finalization import (  # noqa: E402
    InconsistentRecordingFinalizationStateError,
)
from app.services.invitation_validation import (  # noqa: E402
    evaluate_invitation_eligibility,
)

_TOKEN_SERIAL = 0


AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
DEADLINE = NOW + timedelta(minutes=20)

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
    def enable_foreign_keys(dbapi_connection, _connection_record):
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
    """Yield a session over an in-memory SQLite database built from the models."""

    engine = create_engine("sqlite+pysqlite:///:memory:")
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
    name: str = "Cancellation Exam",
    status: ExamStatus = ExamStatus.PUBLISHED,
) -> Exam:
    """Persist one exam in the supplied lifecycle status."""

    exam = Exam(
        name=name,
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=1,
        status=status,
    )
    db.add(exam)
    db.flush()
    return exam


def _next_token_hash() -> str:
    """Return a unique 64-character token hash for one invitation."""

    global _TOKEN_SERIAL
    _TOKEN_SERIAL += 1
    return f"{_TOKEN_SERIAL:064d}"


def make_attempt(
    db: Session,
    exam: Exam,
    *,
    status: AttemptStatus = AttemptStatus.NOT_STARTED,
    token_hash: str | None = None,
    started_at: datetime | None = None,
    deadline_at: datetime | None = None,
    official_score: float | None = None,
    max_score: float | None = None,
) -> AssessmentAttempt:
    """Persist one invitation and its attempt in the supplied status."""

    invitation = ExamInvitation(
        candidate_id=1,
        exam_id=exam.id,
        token_hash=token_hash or _next_token_hash(),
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
        status=status,
        started_at=started_at,
        deadline_at=deadline_at,
        official_score=official_score,
        max_score=max_score,
    )
    db.add(attempt)
    db.flush()
    return attempt


def make_recording(
    db: Session,
    attempt: AssessmentAttempt,
    *,
    source: str = "webcam",
    status: RecordingStatus = RecordingStatus.RECORDING,
    started_at: datetime | None = NOW,
    ended_at: datetime | None = None,
    storage_reference: str | None = "recordings/attempt.webm",
) -> RecordingMetadata:
    """Persist one recording source row for an attempt."""

    recording = RecordingMetadata(
        attempt_id=attempt.id,
        source=source,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
        media_type="video/webm",
        storage_reference=storage_reference,
    )
    db.add(recording)
    db.flush()
    return recording


def persist_valid_webm_chunks(tmp_path, monkeypatch, attempt_id: int, source: str) -> bytes:
    """Store a real WebM fixture as two out-of-order MediaRecorder chunks."""
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    webm = (Path(__file__).parent / "fixtures" / "test-vp9.webm").read_bytes()
    midpoint = len(webm) // 2
    persist_chunk(
        attempt_id=attempt_id,
        source=source,
        chunk_index=1,
        upload=BytesIO(webm[midpoint:]),
    )
    persist_chunk(
        attempt_id=attempt_id,
        source=source,
        chunk_index=0,
        upload=BytesIO(webm[:midpoint]),
    )
    return webm


def make_answer(
    db: Session,
    attempt: AssessmentAttempt,
    *,
    question_text: str = "What is 2 + 2?",
) -> CandidateAnswer:
    """Persist one answered question for an attempt, with its full FK chain."""

    question = ExamQuestion(
        exam_invitation_id=attempt.exam_invitation_id,
        text=question_text,
        score=1,
    )
    db.add(question)
    db.flush()

    correct = ExamQuestionOption(
        exam_invitation_id=attempt.exam_invitation_id,
        exam_question_id=question.id,
        text="4",
        is_correct=True,
        position=1,
    )
    db.add(correct)
    db.flush()

    db.add(
        AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=attempt.exam_invitation_id,
            exam_question_id=question.id,
            position=1,
        )
    )
    db.flush()

    answer = CandidateAnswer(
        attempt_id=attempt.id,
        exam_question_id=question.id,
        selected_option_id=correct.id,
        submitted_at=NOW,
    )
    db.add(answer)
    db.flush()
    return answer


def reload_status(db: Session, attempt_id: int) -> AttemptStatus:
    """Read an attempt's committed status through a fresh statement."""

    return db.scalars(
        select(AssessmentAttempt.status).where(AssessmentAttempt.id == attempt_id)
    ).one()


def reload_exam_status(db: Session, exam_id: int) -> ExamStatus:
    """Read an exam's committed status through a fresh statement."""

    return db.scalars(select(Exam.status).where(Exam.id == exam_id)).one()


@contextmanager
def captured_statements(db: Session):
    """Capture the SQL statements the session runs inside the block."""

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(engine, "before_cursor_execute", record)


@contextmanager
def recorded_service_calls():
    """Record the order of two service calls: the exam lock read and the savepoint.

    SQL statement order cannot answer this question. ``Session.begin_nested()``
    does not emit ``SAVEPOINT`` when it is called -- it defers that to the first
    flush inside the block -- so a savepoint opened before the exam lock and one
    opened after it produce the same statement sequence.

    Scope limit, and it matters: this records **only** ``_load_exam_for_update``
    and ``Session.begin_nested()``. It does not observe ``_lock_attempt``, the
    attempt loop, the recording finalization, or the exam status write. A test
    using it can say where the savepoint sits relative to the exam lock read, and
    nothing more.
    """

    from app.services import exam_cancellation

    events: list[str] = []
    real_load = exam_cancellation._load_exam_for_update
    real_begin_nested = Session.begin_nested

    def load(db, exam_id):
        events.append("lock_read")
        return real_load(db, exam_id)

    def begin_nested(self):
        events.append("begin_nested")
        return real_begin_nested(self)

    exam_cancellation._load_exam_for_update = load
    Session.begin_nested = begin_nested
    try:
        yield events
    finally:
        exam_cancellation._load_exam_for_update = real_load
        Session.begin_nested = real_begin_nested


# ---------------------------------------------------------------------------
# The cancellable set
# ---------------------------------------------------------------------------


def test_cancellable_attempt_statuses_are_exactly_the_two_open_states() -> None:
    """Section 6.2 gives exactly two edges into ``Cancelled``."""

    assert CANCELLABLE_ATTEMPT_STATUSES == {
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
    }


def test_cancellable_set_is_disjoint_from_the_terminal_set() -> None:
    """The two predicates must not overlap, or a terminal attempt could move."""

    from app.services.invitation_validation import TERMINAL_ATTEMPT_STATUSES

    assert CANCELLABLE_ATTEMPT_STATUSES.isdisjoint(TERMINAL_ATTEMPT_STATUSES)
    assert CANCELLABLE_ATTEMPT_STATUSES | TERMINAL_ATTEMPT_STATUSES == set(AttemptStatus)


# ---------------------------------------------------------------------------
# The exam transition
# ---------------------------------------------------------------------------


def test_created_exam_with_no_attempts_is_cancelled(db: Session) -> None:
    """A ``Created`` exam with no attempts moves to ``Cancelled``."""

    exam = make_exam(db, status=ExamStatus.CREATED)

    result = cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert result.id == exam.id
    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


def test_published_exam_with_no_attempts_is_cancelled(db: Session) -> None:
    """A ``Published`` exam with no attempts moves to ``Cancelled``."""

    exam = make_exam(db, status=ExamStatus.PUBLISHED)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


def test_cancel_returns_the_cancelled_exam(db: Session) -> None:
    """The returned object is the cancelled, flushed exam."""

    exam = make_exam(db)

    result = cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    assert result is exam
    assert result.status is ExamStatus.CANCELLED


def test_cancel_does_not_commit_the_callers_transaction(db: Session) -> None:
    """The service flushes but never commits: a rollback undoes everything."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.rollback()

    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# The attempt transitions
# ---------------------------------------------------------------------------


def test_not_started_and_in_progress_attempts_become_cancelled(db: Session) -> None:
    """The two open statuses are the two that move."""

    exam = make_exam(db)
    not_started = make_attempt(db, exam, status=AttemptStatus.NOT_STARTED)
    in_progress = make_attempt(
        db,
        exam,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=5),
        deadline_at=DEADLINE,
    )

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_status(db, not_started.id) is AttemptStatus.CANCELLED
    assert reload_status(db, in_progress.id) is AttemptStatus.CANCELLED


def test_terminal_attempts_are_preserved(db: Session) -> None:
    """``Submitted``, ``Timed Out``, ``Interrupted``, and ``Cancelled`` stay put."""

    exam = make_exam(db)
    submitted = make_attempt(db, exam, status=AttemptStatus.SUBMITTED)
    timed_out = make_attempt(db, exam, status=AttemptStatus.TIMED_OUT)
    interrupted = make_attempt(db, exam, status=AttemptStatus.INTERRUPTED)
    already_cancelled = make_attempt(db, exam, status=AttemptStatus.CANCELLED)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_status(db, submitted.id) is AttemptStatus.SUBMITTED
    assert reload_status(db, timed_out.id) is AttemptStatus.TIMED_OUT
    assert reload_status(db, interrupted.id) is AttemptStatus.INTERRUPTED
    assert reload_status(db, already_cancelled.id) is AttemptStatus.CANCELLED


def test_mixed_attempts_cancel_only_the_open_ones(db: Session) -> None:
    """One exam, every status, one cancellation: only the open rows move."""

    exam = make_exam(db)
    attempts = {
        status: make_attempt(db, exam, status=status)
        for status in (
            AttemptStatus.NOT_STARTED,
            AttemptStatus.IN_PROGRESS,
            AttemptStatus.SUBMITTED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.INTERRUPTED,
            AttemptStatus.CANCELLED,
        )
    }

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    for status, attempt in attempts.items():
        expected = (
            AttemptStatus.CANCELLED
            if status in CANCELLABLE_ATTEMPT_STATUSES
            else status
        )
        assert reload_status(db, attempt.id) is expected, status


def test_cancelled_attempts_are_stamped_with_the_injected_instant(db: Session) -> None:
    """``completed_at`` is the single instant the call read, not a fresh clock."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    completed_at = db.scalars(
        select(AssessmentAttempt.completed_at).where(AssessmentAttempt.id == attempt.id)
    ).one()
    assert completed_at is not None
    assert completed_at.replace(tzinfo=timezone.utc) == NOW


def test_terminal_attempts_keep_their_own_completion_timestamp(db: Session) -> None:
    """A preserved attempt's ``completed_at`` is not rewritten."""

    exam = make_exam(db)
    earlier = NOW - timedelta(hours=2)
    submitted = make_attempt(db, exam, status=AttemptStatus.SUBMITTED)
    submitted.completed_at = earlier
    db.flush()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    completed_at = db.scalars(
        select(AssessmentAttempt.completed_at).where(
            AssessmentAttempt.id == submitted.id
        )
    ).one()
    assert completed_at.replace(tzinfo=timezone.utc) == earlier


def test_attempts_of_another_exam_are_untouched(db: Session) -> None:
    """Cancellation is scoped to one exam."""

    target = make_exam(db, name="Target")
    other = make_exam(db, name="Other")
    target_attempt = make_attempt(db, target, status=AttemptStatus.IN_PROGRESS)
    other_attempt = make_attempt(db, other, status=AttemptStatus.IN_PROGRESS)

    cancel_exam(db, exam_id=target.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_status(db, target_attempt.id) is AttemptStatus.CANCELLED
    assert reload_status(db, other_attempt.id) is AttemptStatus.IN_PROGRESS
    assert reload_exam_status(db, other.id) is ExamStatus.PUBLISHED


# ---------------------------------------------------------------------------
# Idempotence
# ---------------------------------------------------------------------------


def test_repeated_cancellation_is_a_noop(db: Session) -> None:
    """A second cancellation returns the exam and writes nothing."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()
    first_completed_at = db.scalars(
        select(AssessmentAttempt.completed_at).where(AssessmentAttempt.id == attempt.id)
    ).one()

    later = NOW + timedelta(hours=1)
    result = cancel_exam(db, exam_id=exam.id, now_fn=lambda: later)
    db.commit()

    assert result.id == exam.id
    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED
    assert reload_status(db, attempt.id) is AttemptStatus.CANCELLED
    assert (
        db.scalars(
            select(AssessmentAttempt.completed_at).where(
                AssessmentAttempt.id == attempt.id
            )
        ).one()
        == first_completed_at
    )


def test_repeated_cancellation_does_not_touch_terminal_attempts(db: Session) -> None:
    """A repeat leaves a terminal attempt exactly as the first call left it."""

    exam = make_exam(db)
    submitted = make_attempt(db, exam, status=AttemptStatus.SUBMITTED)
    earlier = NOW - timedelta(hours=3)
    submitted.completed_at = earlier
    db.flush()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()
    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW + timedelta(hours=1))
    db.commit()

    assert reload_status(db, submitted.id) is AttemptStatus.SUBMITTED
    assert (
        db.scalars(
            select(AssessmentAttempt.completed_at).where(
                AssessmentAttempt.id == submitted.id
            )
        ).one().replace(tzinfo=timezone.utc)
        == earlier
    )


def test_repeated_cancellation_does_not_flush(db: Session) -> None:
    """The no-op path issues no write at all."""

    exam = make_exam(db, status=ExamStatus.CANCELLED)
    db.commit()

    with captured_statements(db) as statements:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    writes = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
    ]
    assert writes == []


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


def test_missing_exam_is_reported(db: Session) -> None:
    """An unknown exam id raises and changes nothing."""

    with pytest.raises(ExamCancellationNotFoundError):
        cancel_exam(db, exam_id=999, now_fn=lambda: NOW)

    assert db.scalars(select(Exam.id)).all() == []


def test_missing_exam_does_not_roll_back_the_callers_pending_work(
    db: Session,
) -> None:
    """A refusal before any mutation leaves the caller's unit of work alone."""

    exam = make_exam(db, name="Pending")

    with pytest.raises(ExamCancellationNotFoundError):
        cancel_exam(db, exam_id=999, now_fn=lambda: NOW)

    # The caller's own pending insert survives, because the service never
    # mutated anything and therefore had nothing to discard.
    db.commit()
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED


def test_cancelling_a_created_exam_does_not_require_a_publication(
    db: Session,
) -> None:
    """FR-01's lock does not apply: cancellation works on an unstarted exam."""

    exam = make_exam(db, status=ExamStatus.CREATED)
    attempt = make_attempt(db, exam, status=AttemptStatus.NOT_STARTED)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED
    assert reload_status(db, attempt.id) is AttemptStatus.CANCELLED


def test_cancelling_after_an_attempt_started_is_allowed(db: Session) -> None:
    """Cancellation stays possible after the FR-01 lock engages."""

    exam = make_exam(db)
    make_attempt(
        db,
        exam,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=10),
        deadline_at=DEADLINE,
    )

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


# ---------------------------------------------------------------------------
# Preservation of answers and recording metadata
# ---------------------------------------------------------------------------


def test_answers_are_preserved(db: Session) -> None:
    """Cancellation never deletes or rewrites an answer row."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    answer = make_answer(db, attempt)
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    preserved = db.scalars(
        select(CandidateAnswer).where(CandidateAnswer.id == answer.id)
    ).one()
    assert preserved.attempt_id == attempt.id
    assert preserved.selected_option_id == answer.selected_option_id
    assert preserved.submitted_at is not None


def test_recording_metadata_rows_are_preserved(db: Session) -> None:
    """The rows stay, with their storage references intact."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam")
    make_recording(db, attempt, source="screen")
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    recordings = db.scalars(
        select(RecordingMetadata)
        .where(RecordingMetadata.attempt_id == attempt.id)
        .order_by(RecordingMetadata.source)
    ).all()
    assert [recording.source for recording in recordings] == ["screen", "webcam"]
    assert all(
        recording.storage_reference == "recordings/attempt.webm"
        for recording in recordings
    )


def test_active_recordings_are_completed_with_the_injected_instant(
    db: Session, monkeypatch, tmp_path
) -> None:
    """A source still recording is closed, so nothing records past cancellation."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam", status=RecordingStatus.RECORDING)
    make_recording(db, attempt, source="screen", status=RecordingStatus.RECORDING)
    webm = persist_valid_webm_chunks(tmp_path, monkeypatch, attempt.id, "webcam")
    persist_valid_webm_chunks(tmp_path, monkeypatch, attempt.id, "screen")
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    recordings = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt.id)
    ).all()
    assert all(recording.status is RecordingStatus.COMPLETED for recording in recordings)
    assert all(
        recording.ended_at.replace(tzinfo=timezone.utc) == NOW
        for recording in recordings
    )
    assert all(recording.media_type == "video/webm" for recording in recordings)
    assert all(recording.file_size_bytes == len(webm) for recording in recordings)
    assert all(
        (recording_root() / recording.storage_reference).read_bytes() == webm
        for recording in recordings
    )


def test_recording_sources_finalize_independently_when_one_has_no_chunks(
    db: Session, monkeypatch, tmp_path
) -> None:
    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, attempt, source="webcam")
    make_recording(db, attempt, source="screen")
    webm = persist_valid_webm_chunks(tmp_path, monkeypatch, attempt.id, "webcam")
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    recordings = {
        row.source: row
        for row in db.scalars(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt.id)
        ).all()
    }
    assert recordings["webcam"].status is RecordingStatus.COMPLETED
    assert recordings["screen"].status is RecordingStatus.FAILED
    assert (recording_root() / recordings["webcam"].storage_reference).read_bytes() == webm
    assert not (recording_root() / str(attempt.id) / "screen" / "final.webm").exists()


def test_interrupted_source_with_valid_chunks_remains_playable_after_cancellation(
    db: Session, monkeypatch, tmp_path
) -> None:
    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    recording = make_recording(
        db,
        attempt,
        source="webcam",
        status=RecordingStatus.INTERRUPTED,
        started_at=NOW - timedelta(minutes=10),
        ended_at=NOW - timedelta(seconds=30),
    )
    webm = persist_valid_webm_chunks(tmp_path, monkeypatch, attempt.id, "webcam")
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert recording.status is RecordingStatus.COMPLETED
    assert recording.ended_at.replace(tzinfo=timezone.utc) == NOW
    assert recording.media_type == "video/webm"
    assert (recording_root() / recording.storage_reference).read_bytes() == webm


@pytest.mark.parametrize("chunk_indexes", [None, (0, 2)], ids=["no-chunks", "missing-index"])
def test_unusable_recording_chunks_fail_closed(
    db: Session, monkeypatch, tmp_path, chunk_indexes
) -> None:
    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    recording = make_recording(db, attempt, source="webcam")
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    if chunk_indexes:
        webm = (Path(__file__).parent / "fixtures" / "test-vp9.webm").read_bytes()
        midpoint = len(webm) // 2
        for index, content in ((chunk_indexes[0], webm[:midpoint]), (chunk_indexes[1], webm[midpoint:])):
            persist_chunk(
                attempt_id=attempt.id,
                source="webcam",
                chunk_index=index,
                upload=BytesIO(content),
            )
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert recording.status is RecordingStatus.FAILED
    assert recording.ended_at.replace(tzinfo=timezone.utc) == NOW
    assert not (recording_root() / str(attempt.id) / "webcam" / "final.webm").exists()


def test_already_finalized_recordings_are_not_rewritten(db: Session) -> None:
    """Terminal ``Completed`` and ``Failed`` sources keep their stored metadata."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    started = NOW - timedelta(minutes=10)
    ended = NOW - timedelta(minutes=3)
    make_recording(
        db,
        attempt,
        source="webcam",
        status=RecordingStatus.COMPLETED,
        started_at=started,
        ended_at=ended,
    )
    make_recording(
        db,
        attempt,
        source="screen",
        status=RecordingStatus.FAILED,
        started_at=started,
        ended_at=ended,
    )
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    recordings = {
        recording.source: recording
        for recording in db.scalars(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt.id)
        ).all()
    }
    assert recordings["webcam"].status is RecordingStatus.COMPLETED
    assert recordings["screen"].status is RecordingStatus.FAILED
    assert recordings["webcam"].ended_at.replace(tzinfo=timezone.utc) == ended
    assert recordings["screen"].ended_at.replace(tzinfo=timezone.utc) == ended


def test_terminal_attempt_recordings_are_not_finalized(db: Session) -> None:
    """A preserved attempt's live source is left alone, because it is not cancelled."""

    exam = make_exam(db)
    submitted = make_attempt(db, exam, status=AttemptStatus.SUBMITTED)
    recording = make_recording(
        db, submitted, source="webcam", status=RecordingStatus.RECORDING
    )
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    preserved = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.id == recording.id)
    ).one()
    assert preserved.status is RecordingStatus.RECORDING
    assert preserved.ended_at is None


# ---------------------------------------------------------------------------
# No official score
# ---------------------------------------------------------------------------


def test_no_official_score_is_generated(db: Session) -> None:
    """A cancelled attempt ends with no score and no maximum."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_answer(db, attempt)
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == attempt.id
        )
    ).one()
    assert row.official_score is None
    assert row.max_score is None


def test_an_existing_score_is_not_cleared(db: Session) -> None:
    """The service writes no score, in either direction."""

    exam = make_exam(db)
    attempt = make_attempt(
        db,
        exam,
        status=AttemptStatus.IN_PROGRESS,
        official_score=7.5,
        max_score=10,
    )
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    row = db.execute(
        select(AssessmentAttempt.official_score, AssessmentAttempt.max_score).where(
            AssessmentAttempt.id == attempt.id
        )
    ).one()
    assert float(row.official_score) == 7.5
    assert float(row.max_score) == 10


def test_hr_decision_is_not_touched(db: Session) -> None:
    """FR-30 keeps a cancelled attempt's decision unset, and this service agrees."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    row = db.execute(
        select(
            AssessmentAttempt.hr_decision,
            AssessmentAttempt.hr_decided_by_id,
            AssessmentAttempt.hr_decision_updated_at,
        ).where(AssessmentAttempt.id == attempt.id)
    ).one()
    assert row.hr_decision.value == "Unset"
    assert row.hr_decided_by_id is None
    assert row.hr_decision_updated_at is None


# ---------------------------------------------------------------------------
# Failure and rollback
# ---------------------------------------------------------------------------


def test_flush_failure_rolls_back_and_re_raises(db: Session, monkeypatch) -> None:
    """A database failure at the flush leaves the pre-cancellation state."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    def explode(*_args, **_kwargs):
        raise SQLAlchemyError("flush failed")

    monkeypatch.setattr(db, "flush", explode)

    with pytest.raises(SQLAlchemyError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    monkeypatch.undo()
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_recording_finalization_failure_rolls_back_the_whole_cancellation(
    db: Session,
) -> None:
    """A ``Pending`` source aborts the cancellation instead of half-applying it.

    The first attempt is cancelled in the loop before the second one fails, so
    this test proves the rollback discards work the loop had already done.
    """

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, second, source="webcam", status=RecordingStatus.PENDING)
    db.commit()

    with pytest.raises(ExamCancellationRecordingFinalizationError) as error:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    assert error.value.attempt_id == second.id

    # Nothing was committed, and the service rolled back on the caller's behalf.
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS
    assert reload_status(db, second.id) is AttemptStatus.IN_PROGRESS


def test_recording_finalization_failure_cannot_be_committed_by_the_caller(
    db: Session,
) -> None:
    """A caller that swallows the error still cannot persist a partial cancel."""

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, second, source="screen", status=RecordingStatus.STARTING)
    db.commit()

    try:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    except ExamCancellationRecordingFinalizationError:
        pass

    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS
    assert reload_status(db, second.id) is AttemptStatus.IN_PROGRESS


def test_recording_finalization_failure_preserves_recording_metadata(
    db: Session,
) -> None:
    """The failing source is not deleted, and its storage reference survives."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    recording = make_recording(
        db, attempt, source="webcam", status=RecordingStatus.PENDING
    )
    db.commit()

    with pytest.raises(ExamCancellationRecordingFinalizationError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    preserved = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.id == recording.id)
    ).one()
    assert preserved.status is RecordingStatus.PENDING
    assert preserved.storage_reference == "recordings/attempt.webm"


# ---------------------------------------------------------------------------
# Locking and the re-read
# ---------------------------------------------------------------------------


def captured_selects(db: Session, monkeypatch) -> list:
    """Capture the statement objects the service hands to ``Session.scalars``.

    The cursor hook cannot see ``FOR UPDATE`` because SQLite's dialect strips the
    clause before execution. Capturing the statement itself and compiling it for
    PostgreSQL is what proves the service builds a locking read.
    """

    captured: list = []
    real_scalars = db.scalars

    def spy(statement, *args, **kwargs):
        captured.append(statement)
        return real_scalars(statement, *args, **kwargs)

    monkeypatch.setattr(db, "scalars", spy)
    return captured


def compiled_for_postgres(statement) -> str:
    """Compile one statement for PostgreSQL, where ``FOR UPDATE`` survives."""

    from sqlalchemy.dialects import postgresql

    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def test_cancel_locks_the_exam_row_for_update(db: Session, monkeypatch) -> None:
    """The exam is read with ``FOR UPDATE``, and it is the first read."""

    exam = make_exam(db)
    db.commit()

    captured = captured_selects(db, monkeypatch)
    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    compiled = [compiled_for_postgres(statement) for statement in captured]
    exam_reads = [sql for sql in compiled if "FROM exams" in sql]
    assert exam_reads, "the exam was never read"
    assert "FOR UPDATE" in exam_reads[0].upper()
    # The exam lock is taken before anything else is read.
    assert "FROM exams" in compiled[0]


def test_cancel_locks_each_attempt_row_for_update(db: Session, monkeypatch) -> None:
    """Every attempt it considers is read with ``FOR UPDATE``."""

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_attempt(db, exam, status=AttemptStatus.NOT_STARTED)
    db.commit()

    captured = captured_selects(db, monkeypatch)
    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    compiled = [compiled_for_postgres(statement) for statement in captured]
    locking_attempt_reads = [
        sql
        for sql in compiled
        if "FROM assessment_attempts" in sql and "FOR UPDATE" in sql.upper()
    ]
    assert len(locking_attempt_reads) == 2


def test_cancel_reads_attempts_in_ascending_id_order(db: Session, monkeypatch) -> None:
    """The advisory read is ordered by id, which is what keeps two cancellations apart."""

    exam = make_exam(db)
    attempts = [
        make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS) for _ in range(3)
    ]
    db.commit()

    captured = captured_selects(db, monkeypatch)
    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    compiled = [compiled_for_postgres(statement) for statement in captured]
    advisory = [
        sql
        for sql in compiled
        if "FROM assessment_attempts" in sql
        and "ORDER BY assessment_attempts.id ASC" in sql
    ]
    assert advisory, "the advisory read is not ordered by id"
    assert [attempt.id for attempt in attempts] == sorted(
        attempt.id for attempt in attempts
    )


def test_cancel_re_reads_attempt_status_after_locking(
    db: Session, monkeypatch
) -> None:
    """The locked re-read decides the write, not the earlier advisory read.

    The advisory read sees ``In Progress``; the locked re-read sees ``Timed Out``,
    and the attempt is preserved rather than overwritten.

    The ``Timed Out`` write is made through the **same Session**, inside the same
    transaction, immediately before the lock is taken. It is not a second
    connection, not a committed write, and not an independent timeout worker, so
    this test does not demonstrate lock serialization against a concurrent
    transaction. What it does demonstrate is the decision path: the service does
    not act on the status it read before locking, and a row that is no longer
    open by the time it is locked is left alone.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    real_lock_attempt = exam_cancellation._lock_attempt

    def lock_then_race(session: Session, attempt_id: int):
        # Change the row through this same Session, in this same transaction, so
        # the locked read has something other than the advisory read's value to
        # see. This stands in for a concurrent terminal transition; it is not one.
        session.execute(
            text(
                "UPDATE assessment_attempts SET status = 'Timed Out' WHERE id = :id"
            ),
            {"id": attempt_id},
        )
        session.expire_all()
        return real_lock_attempt(session, attempt_id)

    monkeypatch.setattr(exam_cancellation, "_lock_attempt", lock_then_race)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_status(db, attempt.id) is AttemptStatus.TIMED_OUT
    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


def test_locked_attempt_read_refreshes_an_attempt_the_caller_already_loaded(
    db: Session, monkeypatch
) -> None:
    """The locked re-read refreshes a stale identity-map copy instead of reusing it.

    ``populate_existing`` is what makes the re-read real. Without it SQLAlchemy
    returns the instance the caller already holds with its stale attributes, so
    the row is locked while the status decided on came from before the lock. The
    caller here deliberately loads the attempt and does **not** expire it: only
    the query's own refresh can make the ``Timed Out`` value visible.

    The ``Timed Out`` write goes through the **same Session** in the same
    transaction, so nothing here is a concurrent worker or a committed write from
    another connection. The property under test is refresh behaviour -- that the
    service's own locked read is authoritative and does not depend on the caller
    having expired the instance -- not PostgreSQL lock serialization.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    # Populate the identity map with the pre-transition object, exactly as a
    # caller that checks the attempt before cancelling would.
    loaded = db.get(AssessmentAttempt, attempt.id)
    assert loaded is not None
    assert loaded.status is AttemptStatus.IN_PROGRESS

    from app.services import exam_cancellation

    real_lock_attempt = exam_cancellation._lock_attempt

    def lock_then_race(session: Session, attempt_id: int):
        # Same Session, same transaction: no worker, no commit, no waiting on a
        # lock. The identity map still holds ``In Progress``, which is the state
        # the refresh has to overcome.
        session.execute(
            text(
                "UPDATE assessment_attempts SET status = 'Timed Out' WHERE id = :id"
            ),
            {"id": attempt_id},
        )
        locked = real_lock_attempt(session, attempt_id)
        # The refresh is what the service must not have to rely on the caller for.
        assert locked is not None
        assert locked.status is AttemptStatus.TIMED_OUT
        return locked

    monkeypatch.setattr(exam_cancellation, "_lock_attempt", lock_then_race)

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    assert reload_status(db, attempt.id) is AttemptStatus.TIMED_OUT
    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


def test_locked_attempt_read_without_refresh_would_overwrite_a_terminal_status(
    db: Session,
) -> None:
    """The unrefreshed form of the same query is shown failing, so the guard is real.

    This asserts the mechanism, not the service: it proves that ``with_for_update``
    alone hands back the stale identity-map object on this dialect, which is why
    ``_lock_attempt`` carries ``populate_existing``. It is the negative control for
    the test above and needs no monkeypatching of the service.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    stale = db.get(AssessmentAttempt, attempt.id)
    assert stale is not None
    db.execute(
        text("UPDATE assessment_attempts SET status = 'Timed Out' WHERE id = :id"),
        {"id": attempt.id},
    )

    # Without the execution option the locked query returns the stale copy ...
    unrefreshed = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt.id)
        .with_for_update()
    ).one_or_none()
    assert unrefreshed is not None
    assert unrefreshed.status is AttemptStatus.IN_PROGRESS

    # ... and with it, the row as committed.
    refreshed = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    assert refreshed is not None
    assert refreshed.status is AttemptStatus.TIMED_OUT

    db.rollback()


def test_cancel_re_reads_before_writing_any_attempt(db: Session) -> None:
    """The attempt row is read before it is written, never written blind."""

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    with captured_statements(db) as statements:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    first_attempt_read = next(
        index
        for index, statement in enumerate(statements)
        if "FROM assessment_attempts" in statement
        and statement.lstrip().upper().startswith("SELECT")
    )
    first_attempt_write = next(
        index
        for index, statement in enumerate(statements)
        if statement.lstrip().upper().startswith("UPDATE")
        and "assessment_attempts" in statement
    )
    assert first_attempt_read < first_attempt_write


# ---------------------------------------------------------------------------
# Downstream guards
# ---------------------------------------------------------------------------


def test_cancelled_exam_makes_the_invitation_unusable(db: Session) -> None:
    """The existing eligibility rules already refuse a cancelled exam."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    db.commit()

    invitation = db.scalars(
        select(ExamInvitation).where(ExamInvitation.id == attempt.exam_invitation_id)
    ).one()
    refreshed_exam = db.scalars(select(Exam).where(Exam.id == exam.id)).one()
    refreshed_attempt = db.scalars(
        select(AssessmentAttempt).where(AssessmentAttempt.id == attempt.id)
    ).one()

    outcome = evaluate_invitation_eligibility(
        invitation=invitation,
        exam=refreshed_exam,
        attempt=refreshed_attempt,
        now=NOW,
    )
    assert outcome is InvitationValidationOutcome.CANCELLED


def test_cancelled_attempt_is_terminal_for_the_invitation() -> None:
    """A cancelled attempt is in the terminal set, so a resume is refused."""

    from app.services.invitation_validation import TERMINAL_ATTEMPT_STATUSES

    assert AttemptStatus.CANCELLED in TERMINAL_ATTEMPT_STATUSES


def test_cancelled_attempt_is_not_eligible_for_a_recording_session() -> None:
    """Recording initialization admits only the two open statuses."""

    from app.services.recording_session import ELIGIBLE_ATTEMPT_STATUSES

    assert AttemptStatus.CANCELLED not in ELIGIBLE_ATTEMPT_STATUSES
    assert ELIGIBLE_ATTEMPT_STATUSES == CANCELLABLE_ATTEMPT_STATUSES


def test_cancelled_attempt_is_refused_by_official_scoring() -> None:
    """FR-25 refuses a score for a cancelled attempt."""

    from app.services.official_score_calculation import ELIGIBLE_STATUSES

    assert AttemptStatus.CANCELLED not in ELIGIBLE_STATUSES


# ---------------------------------------------------------------------------
# The caller's outer transaction
# ---------------------------------------------------------------------------
#
# ``cancel_exam`` writes inside a savepoint, so a failure undoes the cancellation
# and leaves everything else in the caller's transaction alone. These tests are
# the ones that pin that down: each one puts unrelated pending work in the
# session, forces a failure, and then commits to prove what actually survived.


def make_unrelated_work(db: Session) -> Exam:
    """Stage a second exam as the caller's own pending work, unflushed.

    It is deliberately a real row in the same tables the service writes, because
    the point of the savepoint is that unrelated work survives a failure in the
    cancellation path. A stub object would not prove that.
    """

    pending = Exam(
        name="Caller Pending Exam",
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=1,
        status=ExamStatus.CREATED,
    )
    db.add(pending)
    # Not flushed: the caller has not committed this yet.
    return pending


def test_cancellation_failure_preserves_the_callers_pending_work(
    db: Session,
) -> None:
    """A recording failure does not cost the caller its unrelated pending row.

    ``begin_nested()`` flushes pending state before the savepoint opens, so the
    caller's row is already in the outer transaction and outside the rollback
    boundary. Under the previous ``db.rollback()`` this row would have been lost.
    """

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, second, source="webcam", status=RecordingStatus.PENDING)
    db.commit()

    pending = make_unrelated_work(db)
    assert pending.id is None  # nothing was flushed by the test itself

    with pytest.raises(ExamCancellationRecordingFinalizationError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    # The caller keeps its own work and can commit it.
    db.commit()

    survived = db.scalars(
        select(Exam).where(Exam.name == "Caller Pending Exam")
    ).one()
    assert survived.status is ExamStatus.CREATED

    # ... while the cancellation left nothing behind.
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS
    assert reload_status(db, second.id) is AttemptStatus.IN_PROGRESS


def test_caller_can_commit_after_a_failure_without_partial_cancellation(
    db: Session,
) -> None:
    """Swallowing the error and committing keeps the caller's work, not the cancel.

    This is the combination that matters: the caller is not forced to roll back
    its whole transaction to avoid persisting a half-applied cancellation.
    """

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    recording = make_recording(
        db, second, source="screen", status=RecordingStatus.STARTING
    )
    db.commit()

    pending = make_unrelated_work(db)

    try:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)
    except ExamCancellationRecordingFinalizationError:
        pass

    db.commit()

    # The caller's work committed.
    assert db.scalars(select(Exam).where(Exam.id == pending.id)).one_or_none()

    # No partial cancellation: exam, both attempts, and the failing source are
    # exactly as they were.
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS
    assert reload_status(db, second.id) is AttemptStatus.IN_PROGRESS
    preserved = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.id == recording.id)
    ).one()
    assert preserved.status is RecordingStatus.STARTING
    assert preserved.ended_at is None


def test_failed_cancellation_leaves_no_recordings_finalized(
    db: Session,
) -> None:
    """The attempt cancelled before the failure keeps its recording untouched.

    The first attempt's sources *were* completed by the loop before the second
    attempt failed. Rolling the savepoint back must undo that too, so no source
    is left half-closed against an exam that is still published.
    """

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    first_recording = make_recording(
        db,
        first,
        source="webcam",
        status=RecordingStatus.RECORDING,
        started_at=NOW - timedelta(minutes=10),
        ended_at=None,
    )
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, second, source="webcam", status=RecordingStatus.PENDING)
    db.commit()

    with pytest.raises(ExamCancellationRecordingFinalizationError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    db.commit()

    restored = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.id == first_recording.id)
    ).one()
    assert restored.status is RecordingStatus.RECORDING
    assert restored.ended_at is None
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS


def test_caller_pending_work_survives_a_database_failure(
    db: Session, monkeypatch
) -> None:
    """A ``SQLAlchemyError`` from the flush also leaves the caller's work intact."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    pending = make_unrelated_work(db)

    def explode(*_args, **_kwargs):
        raise SQLAlchemyError("flush failed")

    monkeypatch.setattr(db, "flush", explode)

    with pytest.raises(SQLAlchemyError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    monkeypatch.undo()

    # The savepoint was discarded, not the caller's transaction.
    assert db.in_transaction()
    db.commit()

    assert db.scalars(select(Exam).where(Exam.id == pending.id)).one_or_none()
    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_successful_cancellation_still_commits_with_the_callers_work(
    db: Session,
) -> None:
    """The savepoint does not detach the cancellation from the caller's commit.

    A successful call must still flush (so the caller sees the ids and the
    statuses) and must still be undoable by the caller, which is the behaviour
    the savepoint must not change.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    pending = make_unrelated_work(db)

    cancelled = cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    # Flushed, not committed: the caller's session and the cancellation are one
    # unit of work until it commits.
    assert cancelled.status is ExamStatus.CANCELLED
    assert db.in_transaction()

    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED
    assert reload_status(db, attempt.id) is AttemptStatus.CANCELLED
    assert db.scalars(select(Exam).where(Exam.id == pending.id)).one_or_none()


def test_a_pre_flush_failure_writes_nothing_of_its_own(
    db: Session, monkeypatch
) -> None:
    """A failure raised by ``begin_nested()`` leaves no cancellation staged.

    **This is a control-flow test, not a proof of SQLAlchemy's pre-flush.** The
    ``begin_nested()`` call is monkeypatched to raise, so what it establishes is
    the shape of the service's own handling: the savepoint is opened outside the
    ``try``, so an exception from it reaches the caller untouched, no
    ``savepoint.rollback()`` is attempted on a savepoint that never existed, and
    the service has written nothing by that point.

    The real pre-flush, with a genuinely invalid pending row and the session state
    it leaves behind, is covered separately by
    ``test_the_real_pre_flush_failure_leaves_the_session_unusable_until_rollback``.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    def refuse_to_open(*_args, **_kwargs):
        raise SQLAlchemyError("pre-flush failed")

    monkeypatch.setattr(db, "begin_nested", refuse_to_open)

    with pytest.raises(SQLAlchemyError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    monkeypatch.undo()
    db.rollback()

    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_the_savepoint_is_opened_before_the_loop_and_after_the_exam_lock(
    db: Session,
) -> None:
    """The savepoint is opened after the exam lock read, once per call.

    This is the structural fact the three failure points in the module docstring
    depend on: everything that can fail *before* the savepoint leaves no savepoint
    to roll back, and everything that can fail *after* it is undoable without
    touching the caller's transaction.

    What is asserted is exactly what ``recorded_service_calls`` observes: the
    service calls ``_load_exam_for_update`` first and ``Session.begin_nested()``
    second, once, and the call succeeds. It does **not** record the attempt lock,
    the attempt loop, or the exam status write -- those are not instrumented, and
    the final assertion below only confirms the call completed. The attempt-lock
    order is covered by ``test_cancel_locks_each_attempt_row_for_update`` and the
    re-read by ``test_cancel_re_reads_attempt_status_after_locking``.
    """

    exam = make_exam(db)
    make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    with recorded_service_calls() as events:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    # The exam lock read happens first, then the savepoint opens. One savepoint
    # for the whole call, not one per attempt.
    assert events == ["lock_read", "begin_nested"], events

    # The call completed and committed its work. This says nothing about where the
    # attempt lock or the status write happened -- neither is instrumented here.
    assert reload_exam_status(db, exam.id) is ExamStatus.CANCELLED


def test_the_real_pre_flush_failure_leaves_the_session_unusable_until_rollback(
    db: Session, monkeypatch
) -> None:
    """SQLAlchemy's own pre-flush failure leaves the caller a failed session.

    This uses the real ``Session.begin_nested()`` and a genuinely invalid pending
    ORM row, so the failure comes from the database's own CHECK constraint rather
    than from anything the test raises. What it pins down:

    * the pre-flush really was attempted -- the ``INSERT INTO exams`` for the
      invalid row reaches the driver and is rejected;
    * ``cancel_exam`` wrote nothing: exam, attempt, and recording are all exactly
      as they were;
    * the session is left failed, so the caller has to recover before it can use
      it again;
    * ``rollback`` is that recovery, and the caller's unrelated committed state
      survives it;
    * the caller **cannot** commit here. The service offers no such promise for
      this failure point, and this test asserts the opposite so the docstring and
      the code agree.

    ``autoflush`` is disabled for the call on purpose. With autoflush on, the
    invalid row is flushed by the exam lock read instead, one statement earlier,
    and the pre-flush is never reached; that variant is the test below. Both are
    real failures of the same pending work at the two points the docstring
    distinguishes.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    recording = make_recording(
        db,
        attempt,
        source="webcam",
        status=RecordingStatus.RECORDING,
        started_at=NOW - timedelta(minutes=10),
        ended_at=None,
    )
    db.commit()

    # Read the ids before the invalid row exists; see the note in the lock-read
    # test below for why.
    exam_id = exam.id
    attempt_id = attempt.id

    # The caller's own work, invalid on its face: the table's CHECK requires
    # duration_minutes between 20 and 25.
    invalid = Exam(
        name="Pre Flush Invalid Exam",
        duration_minutes=30,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=1,
        status=ExamStatus.CREATED,
    )
    db.add(invalid)

    # Keep the failure at begin_nested() rather than at the lock read.
    monkeypatch.setattr(db, "autoflush", False)

    with recorded_service_calls() as events:
        with captured_statements(db) as statements:
            with pytest.raises(IntegrityError):
                cancel_exam(db, exam_id=exam_id, now_fn=lambda: NOW)

    # The service got as far as asking for the savepoint, and the failure came
    # from inside that request rather than from the lock read.
    assert events == ["lock_read", "begin_nested"], events

    # The real pre-flush was attempted, not skipped: the invalid INSERT reached
    # the driver and the database's CHECK refused it.
    assert any(
        statement.lstrip().upper().startswith("INSERT INTO EXAMS")
        for statement in statements
    )

    # No cancellation was staged before the failure. The service writes nothing
    # until the loop runs, and the loop never started.
    writes = [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("UPDATE", "DELETE"))
    ]
    assert writes == []

    # The session is failed: queries and commit both refuse until recovery.
    assert db.in_transaction()
    with pytest.raises(PendingRollbackError):
        db.execute(select(Exam.id)).all()
    with pytest.raises(PendingRollbackError):
        db.commit()

    # The caller recovers by rolling back, and nothing it committed was lost.
    db.rollback()

    assert reload_exam_status(db, exam_id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt_id) is AttemptStatus.IN_PROGRESS

    preserved = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.id == recording.id)
    ).one()
    assert preserved.status is RecordingStatus.RECORDING
    assert preserved.ended_at is None

    # The invalid row was discarded with the rollback, as its own work should be.
    assert db.scalars(
        select(Exam.id).where(Exam.name == "Pre Flush Invalid Exam")
    ).all() == []


def test_an_invalid_pending_row_fails_the_exam_lock_read_before_any_savepoint(
    db: Session,
) -> None:
    """With autoflush on, the same invalid row fails at the lock read instead.

    This is failure point 3 in the module docstring: the exam lock is a query, it
    autoflushes, and the caller's invalid work surfaces there. No savepoint is
    opened, so there is nothing for the service to roll back, and the session is
    left failed exactly as in the pre-flush case.

    No monkeypatching: the session, the flush, and the constraint are all real.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    # Read the ids while the instances are still fresh. ``db.commit()`` expires
    # them, and touching ``exam.id`` afterwards would emit a refresh SELECT whose
    # autoflush raises the very IntegrityError this test is about -- in the test,
    # before ``cancel_exam`` is ever entered.
    exam_id = exam.id
    attempt_id = attempt.id

    invalid = Exam(
        name="Lock Read Invalid Exam",
        duration_minutes=30,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=1,
        status=ExamStatus.CREATED,
    )
    db.add(invalid)

    # The service must never reach begin_nested(): the lock read fails first, so
    # there is no savepoint to roll back. Recorded from the calls themselves,
    # because begin_nested() emits its SAVEPOINT lazily and would leave no trace
    # in the statement log.
    with recorded_service_calls() as events:
        with pytest.raises(IntegrityError):
            cancel_exam(db, exam_id=exam_id, now_fn=lambda: NOW)

    # The service was entered, took the lock read, and stopped there.
    assert events == ["lock_read"], events

    assert db.in_transaction()
    with pytest.raises(PendingRollbackError):
        db.commit()

    db.rollback()

    assert reload_exam_status(db, exam_id) is ExamStatus.PUBLISHED
    assert reload_status(db, attempt_id) is AttemptStatus.IN_PROGRESS


def test_the_service_never_rolls_back_the_callers_transaction(
    db: Session, monkeypatch
) -> None:
    """``db.rollback()`` is never called: only the savepoint is rolled back.

    A spy on ``Session.rollback`` is the direct assertion. The behaviour is
    already covered above; this test names the mechanism so a future change that
    reintroduces ``db.rollback()`` fails loudly instead of quietly passing.
    """

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    make_recording(db, second, source="webcam", status=RecordingStatus.PENDING)
    db.commit()

    outer_rollbacks: list[bool] = []
    real_rollback = db.rollback

    def spy_rollback():
        outer_rollbacks.append(True)
        return real_rollback()

    monkeypatch.setattr(db, "rollback", spy_rollback)

    with pytest.raises(ExamCancellationRecordingFinalizationError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    assert outer_rollbacks == []


def test_cancel_exam_does_not_commit(db: Session, monkeypatch) -> None:
    """The service never calls ``Session.commit``, on success or on failure.

    Two separate exams are used on purpose: cancelling the same exam twice would
    make the second call an idempotent no-op and never reach the failure path.
    """

    succeeding = make_exam(db, name="Succeeding Exam")
    make_attempt(db, succeeding, status=AttemptStatus.IN_PROGRESS)

    failing = make_exam(db, name="Failing Exam")
    make_attempt(db, failing, status=AttemptStatus.IN_PROGRESS)
    failing_second = make_attempt(db, failing, status=AttemptStatus.IN_PROGRESS)
    make_recording(
        db, failing_second, source="webcam", status=RecordingStatus.PENDING
    )
    db.commit()

    commits: list[bool] = []
    real_commit = db.commit

    def spy_commit():
        commits.append(True)
        return real_commit()

    monkeypatch.setattr(db, "commit", spy_commit)

    cancel_exam(db, exam_id=succeeding.id, now_fn=lambda: NOW)

    with pytest.raises(ExamCancellationRecordingFinalizationError):
        cancel_exam(db, exam_id=failing.id, now_fn=lambda: NOW)

    assert commits == []


# ---------------------------------------------------------------------------
# Database error identity
# ---------------------------------------------------------------------------


def test_a_database_error_from_finalization_remains_a_database_error(
    db: Session, monkeypatch
) -> None:
    """``SQLAlchemyError`` is not relabelled as a recording-finalization failure."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    def explode(*_args, **_kwargs):
        raise SQLAlchemyError("recording select failed")

    monkeypatch.setattr(exam_cancellation, "finalize_attempt_recordings", explode)

    with pytest.raises(SQLAlchemyError) as error:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    assert not isinstance(error.value, ExamCancellationRecordingFinalizationError)


def test_a_programming_error_from_finalization_is_not_relabelled(
    db: Session, monkeypatch
) -> None:
    """An unexpected ``TypeError`` propagates as itself, not as a domain error."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    def explode(*_args, **_kwargs):
        raise TypeError("unexpected arity")

    monkeypatch.setattr(exam_cancellation, "finalize_attempt_recordings", explode)

    with pytest.raises(TypeError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)


def test_a_recording_state_error_is_still_classified_as_a_recording_error(
    db: Session, monkeypatch
) -> None:
    """``RecordingFinalizationError`` remains the one thing that is wrapped."""

    exam = make_exam(db)
    attempt = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    def explode(*_args, **_kwargs):
        raise InconsistentRecordingFinalizationStateError("sources are pending")

    monkeypatch.setattr(exam_cancellation, "finalize_attempt_recordings", explode)

    with pytest.raises(ExamCancellationRecordingFinalizationError) as error:
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    assert error.value.attempt_id == attempt.id
    assert isinstance(error.value.__cause__, InconsistentRecordingFinalizationStateError)


def test_a_database_error_from_finalization_leaves_partial_state_undone(
    db: Session, monkeypatch
) -> None:
    """The savepoint is rolled back on a database failure too, not only on a domain one.

    The first attempt is already cancelled when finalization blows up on the
    second, so this proves the discard is not limited to the recording-error path.
    """

    exam = make_exam(db)
    first = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    second = make_attempt(db, exam, status=AttemptStatus.IN_PROGRESS)
    db.commit()

    from app.services import exam_cancellation

    real_finalize = exam_cancellation.finalize_attempt_recordings

    def fail_on_second(session, attempt_id, *, now_fn=None):
        if attempt_id == second.id:
            raise SQLAlchemyError("finalization failed")
        return real_finalize(session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(exam_cancellation, "finalize_attempt_recordings", fail_on_second)

    with pytest.raises(SQLAlchemyError):
        cancel_exam(db, exam_id=exam.id, now_fn=lambda: NOW)

    db.commit()

    assert reload_exam_status(db, exam.id) is ExamStatus.PUBLISHED
    assert reload_status(db, first.id) is AttemptStatus.IN_PROGRESS
    assert reload_status(db, second.id) is AttemptStatus.IN_PROGRESS
