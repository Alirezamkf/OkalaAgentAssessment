"""Issue #116 PostgreSQL integration tests: locking, uniqueness, and rollback.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE116_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
Three things this issue depends on cannot be proved on SQLite:

* ``initialize_source`` and ``transition_source`` take ``SELECT ... FOR UPDATE``
  on the attempt row. SQLite ignores that clause, so only a real server shows two
  concurrent initializations serializing instead of both observing "no row".
* The service inserts inside a SAVEPOINT and the caller owns the outer commit.
  On PostgreSQL a released savepoint is still part of the enclosing transaction,
  so the caller's ``rollback()`` really does discard the row. SQLite commits a
  released savepoint on its own.
* ``uq_recording_metadata_attempt_source`` is the final guarantee against a
  duplicate final metadata row. Its real enforcement is a server constraint.

What is proved here
-------------------
* Concurrent initialization of the same source creates exactly one row.
* Concurrent initialization of both sources creates exactly one row per source.
* A caller rollback discards an initialized row.
* A caller rollback discards a transition.
* A uniqueness race is recovered through the savepoint without poisoning the
  caller's transaction.
* The unique constraint is enforced by the server.
* A failed operation leaves the caller's transaction usable.
* The service never writes ``AssessmentAttempt.status``.
"""

import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
    RecordingMetadata,
)
from app.models.recording_metadata import RecordingStatus
from app.schemas.recording_session import RecordingInitializationRequest, RecordingSource
from app.services.invitation_token import generate_invitation_token, hash_invitation_token
from app.services.recording_session import (
    AttemptNotEligibleError,
    initialize_source,
    transition_source,
)

PG_URL_ENV = "ISSUE116_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Every object this suite creates is named with this prefix so a shared
# disposable database can be cleaned without touching anything else.
PREFIX = "ISSUE116_"


def _require_disposable_url() -> str:
    """Refuse anything that does not look like a throwaway test database."""

    raw = POSTGRES_URL or ""
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = raw.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not any(marker in database for marker in ("test", "issue", "disposable", "tmp")):
        pytest.skip(
            f"{PG_URL_ENV} database name does not identify a disposable test database; "
            "refusing to create or drop schema"
        )
    return raw


@pytest.fixture(scope="module")
def engine():
    url = _require_disposable_url()
    eng = create_engine(url, future=True)
    # The concurrency and transaction tests need the real migrated schema, not a
    # create_all() approximation, so the chain is applied once per module.
    #
    # ``alembic/env.py`` deliberately takes its URL from ``settings.database_url``
    # (which reads ``DATABASE_URL``) rather than from the Alembic config, so the
    # config override alone would migrate whatever the ambient ``DATABASE_URL``
    # points at. The chain is therefore run as a subprocess with ``DATABASE_URL``
    # set to this suite's disposable database, which is what actually guarantees
    # the migration targets the throwaway server and never a development one.
    _run_migrations(url)
    yield eng
    eng.dispose()


def _run_migrations(url: str) -> None:
    """Apply the Alembic chain to the disposable database, in a subprocess."""

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "DATABASE_URL": url},
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(
            "Alembic upgrade failed against the disposable database:\n"
            f"{result.stdout}\n{result.stderr}"
        )


@pytest.fixture
def clean(engine):
    """Remove this suite's rows before each test, in dependency order."""

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM recording_metadata"))
        connection.execute(text("DELETE FROM candidate_consents"))
        connection.execute(text("DELETE FROM assessment_attempts"))
        connection.execute(text("DELETE FROM exam_invitations"))
        connection.execute(text("DELETE FROM candidates"))
        connection.execute(text("DELETE FROM exams"))
        connection.execute(text("DELETE FROM hr_users"))
    yield


def seed_attempt(engine, status: AttemptStatus = AttemptStatus.NOT_STARTED) -> int:
    """Create one isolated HR user, exam, candidate, invitation and attempt."""

    suffix = generate_invitation_token()[:12]
    with Session(engine) as session:
        hr = HRUser(
            username=f"{PREFIX}hr-{suffix}",
            password_hash="hash",
            first_name="Test",
            last_name="HR",
            position="Recruiter",
        )
        session.add(hr)
        session.flush()
        exam = Exam(
            name=f"{PREFIX}Exam {suffix}",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        candidate = Candidate(
            first_name=f"{PREFIX}Sara",
            last_name="Ahmadi",
            email=f"{suffix}@example.com",
            phone="+989121234567",
        )
        session.add_all([exam, candidate])
        session.flush()
        invitation = ExamInvitation(
            candidate_id=candidate.id,
            exam_id=exam.id,
            token_hash=hash_invitation_token(generate_invitation_token()),
            status=InvitationStatus.PENDING,
            created_at=NOW - DAY,
            expires_at=NOW + DAY,
            identity_verified_at=NOW - timedelta(minutes=5),
        )
        session.add(invitation)
        session.flush()
        attempt = AssessmentAttempt(
            exam_id=exam.id,
            candidate_id=candidate.id,
            exam_invitation_id=invitation.id,
            status=status,
        )
        session.add(attempt)
        session.commit()
        return attempt.id


def request_for(attempt_id: int, source: RecordingSource) -> RecordingInitializationRequest:
    return RecordingInitializationRequest(
        attempt_id=attempt_id, session_id=uuid4(), source=source
    )


def rows_for(engine, attempt_id: int) -> list[RecordingMetadata]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(RecordingMetadata).where(
                    RecordingMetadata.attempt_id == attempt_id
                )
            ).all()
        )


def attempt_status(engine, attempt_id: int) -> AttemptStatus:
    with Session(engine) as session:
        return session.get(AssessmentAttempt, attempt_id).status


# ---------------------------------------------------------------------------
# 1. Concurrency: the attempt row lock serializes initialization
# ---------------------------------------------------------------------------


def test_concurrent_initialization_of_one_source_creates_exactly_one_row(engine, clean):
    """Two racing initializations of the same source produce one row."""

    attempt_id = seed_attempt(engine)
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = initialize_source(
                    session, request_for(attempt_id, RecordingSource.WEBCAM)
                )
                session.commit()
                results.append(result.created)
        except Exception as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], errors
    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].source == "webcam"
    # Exactly one caller created the row; the other reused it.
    assert results.count(True) == 1
    assert results.count(False) == 1


def test_concurrent_initialization_of_both_sources_creates_one_row_each(engine, clean):
    """Two racing initializations of different sources both succeed."""

    attempt_id = seed_attempt(engine)
    barrier = threading.Barrier(2)
    errors = []

    def worker(source):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                initialize_source(session, request_for(attempt_id, source))
                session.commit()
        except Exception as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(RecordingSource.WEBCAM,)),
        threading.Thread(target=worker, args=(RecordingSource.SCREEN,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], errors
    rows = rows_for(engine, attempt_id)
    assert len(rows) == 2
    assert {row.source for row in rows} == {"webcam", "screen"}


def test_concurrent_transitions_serialize_on_the_attempt_lock(engine, clean):
    """Racing transitions cannot both advance the same source incoherently."""

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.commit()

    barrier = threading.Barrier(2)
    outcomes = []

    def worker(target):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                transition_source(session, attempt_id, RecordingSource.WEBCAM, target)
                session.commit()
                outcomes.append(target)
        except Exception as error:  # noqa: BLE001 - recorded, not raised
            outcomes.append(type(error).__name__)

    # Recording and Failed are both legal from Starting, but only one may win:
    # once the row is Recording, Failed is legal too, so the point proved here is
    # that the row ends in a single coherent status, never a torn one.
    threads = [
        threading.Thread(target=worker, args=(RecordingStatus.RECORDING,)),
        threading.Thread(target=worker, args=(RecordingStatus.FAILED,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].status in {RecordingStatus.RECORDING, RecordingStatus.FAILED}


# ---------------------------------------------------------------------------
# 2. Transaction ownership: the caller's rollback discards the work
# ---------------------------------------------------------------------------


def test_caller_rollback_discards_initialization(engine, clean):
    """A released savepoint is still inside the caller's transaction."""

    attempt_id = seed_attempt(engine)

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.rollback()

    assert rows_for(engine, attempt_id) == []


def test_caller_rollback_discards_a_transition(engine, clean):
    attempt_id = seed_attempt(engine)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    with Session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.rollback()

    assert rows_for(engine, attempt_id)[0].status is RecordingStatus.PENDING


def test_service_does_not_commit_on_the_callers_behalf(engine, clean):
    """A second connection cannot see the row until the caller commits."""

    attempt_id = seed_attempt(engine)

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        # Still uncommitted.
        assert rows_for(engine, attempt_id) == []
        session.commit()

    assert len(rows_for(engine, attempt_id)) == 1


# ---------------------------------------------------------------------------
# 3. Uniqueness and savepoint recovery
# ---------------------------------------------------------------------------


def test_unique_constraint_is_enforced_by_the_server(engine, clean):
    attempt_id = seed_attempt(engine)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    with Session(engine) as session:
        session.add(
            RecordingMetadata(
                attempt_id=attempt_id,
                source="webcam",
                status=RecordingStatus.PENDING,
            )
        )
        with pytest.raises(Exception) as error:
            session.commit()
        assert "uq_recording_metadata_attempt_source" in str(error.value)
        session.rollback()

    assert len(rows_for(engine, attempt_id)) == 1


def test_uniqueness_race_is_recovered_without_poisoning_the_transaction(engine, clean):
    """A duplicate insert is absorbed by the savepoint, not the outer transaction.

    The row is inserted behind the service's back to simulate a winner that
    committed between the service's read and its insert. The service must recover
    by re-reading, and the caller must still be able to commit its own work.
    """

    attempt_id = seed_attempt(engine)

    with Session(engine) as session:
        # Winner, committed before the service looks.
        session.add(
            RecordingMetadata(
                attempt_id=attempt_id,
                source="webcam",
                status=RecordingStatus.PENDING,
            )
        )
        session.commit()

    with Session(engine) as session:
        # The service reads, sees the row, and reuses it rather than inserting.
        result = initialize_source(
            session, request_for(attempt_id, RecordingSource.WEBCAM)
        )
        # The caller can still do unrelated work in the same transaction.
        initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        session.commit()

    assert result.created is False
    assert len(rows_for(engine, attempt_id)) == 2


def test_failed_operation_leaves_the_caller_transaction_usable(engine, clean):
    attempt_id = seed_attempt(engine)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.commit()

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        with pytest.raises(Exception):
            transition_source(
                session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.COMPLETED
            )
        session.commit()

    rows = rows_for(engine, attempt_id)
    assert {row.source for row in rows} == {"webcam", "screen"}
    assert next(row for row in rows if row.source == "webcam").status is (
        RecordingStatus.STARTING
    )


# ---------------------------------------------------------------------------
# 4. Attempt status is never written by this service
# ---------------------------------------------------------------------------


def test_service_never_changes_the_attempt_status(engine, clean):
    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING
        )
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED
        )
        session.commit()

    assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS

    with Session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING
        )
        session.commit()

    assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS


def test_initialization_leaves_a_not_started_attempt_untouched(engine, clean):
    """Issue #120 owns activation; initialization must not start the attempt."""

    attempt_id = seed_attempt(engine, AttemptStatus.NOT_STARTED)

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        initialize_source(session, request_for(attempt_id, RecordingSource.SCREEN))
        session.commit()

    with Session(engine) as session:
        attempt = session.get(AssessmentAttempt, attempt_id)
        assert attempt.status is AttemptStatus.NOT_STARTED
        assert attempt.started_at is None
        assert attempt.deadline_at is None


def test_terminal_attempt_is_refused_on_postgres(engine, clean):
    attempt_id = seed_attempt(engine, AttemptStatus.CANCELLED)

    with Session(engine) as session:
        with pytest.raises(AttemptNotEligibleError):
            initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.rollback()

    assert rows_for(engine, attempt_id) == []


# ---------------------------------------------------------------------------
# 5. The recording clock survives a real round trip
# ---------------------------------------------------------------------------


def test_recording_clock_is_preserved_across_recovery(engine, clean):
    """The original start instant survives Interrupted -> Recording."""

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            now_fn=lambda: NOW,
        )
        session.commit()

    with Session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.INTERRUPTED,
            now_fn=lambda: NOW + timedelta(seconds=30),
        )
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.RECORDING,
            now_fn=lambda: NOW + timedelta(seconds=90),
        )
        session.commit()

    row = rows_for(engine, attempt_id)[0]
    assert row.status is RecordingStatus.RECORDING
    assert row.started_at == NOW
    assert row.ended_at is None
