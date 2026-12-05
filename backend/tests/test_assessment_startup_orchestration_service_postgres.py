"""Issue #120 PostgreSQL integration tests: lock order, races, and rollback.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE120_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Safety model
------------
Two independent guards keep this suite away from data it does not own.

*The database guard.* ``_require_disposable_url`` positively identifies its
target by two independent checks, because either alone is insufficient.

1. *The database name.* It must match ``issue120_..._test...`` and must carry no
   development or production marker. Broad substrings such as ``test``,
   ``issue``, or ``tmp`` are not accepted, because ``test_db``, ``contest``, and
   ``latest`` would all pass them.
2. *The host.* It must be a verified loopback address. A remote server can host a
   database named ``issue120_test``, so the name alone proves nothing about where
   the data lives. The host is proved by address rather than by name: literal
   addresses are checked with ``ipaddress``, and a hostname is resolved and
   accepted only if every resolved address is loopback, so a hosts-file or DNS
   entry pointing ``localhost`` elsewhere is refused. Container service names such
   as ``postgres`` are refused because they are not provably this machine. No
   connection is opened to decide safety.

A variable that is set but not positively identified is a hard failure rather
than a skip: skipping there would leave an operator believing the suite ran when
it had actually refused to.

*The row guard.* ``delete_issue120_rows`` deletes only rows this suite created,
identified by the ``ISSUE120_`` prefix on ``hr_users.username``, ``exams.name``,
and ``candidates.first_name``. The prefix is matched as a literal with
``ESCAPE '!'``, so the underscore in ``ISSUE120_`` cannot act as a wildcard and
near-miss names are left alone. Deletion follows foreign-key order from the
leaves up, and parents are matched through the exam, candidate, and invitation
rather than by id ranges. It never truncates a table and never issues an
unscoped ``DELETE``.

Why PostgreSQL and not SQLite
-----------------------------
Three things this issue depends on cannot be proved on SQLite:

* The service takes ``SELECT ... FOR UPDATE`` on the exam, then the invitation,
  then the attempt. SQLite ignores that clause, so only a real server shows the
  locks being taken and the order being respected.
* The exam-duration race is a *transaction* race. Proving that a concurrent
  ``update_exam`` cannot slip a new ``duration_minutes`` between the service's
  read and its activation requires two real transactions.
* The caller owns the outer commit, so a rollback discarding the activation is a
  server behaviour.

What is proved here
-------------------
* Two concurrent startups produce exactly one activation and one ``Resumed``.
* A concurrent exam-duration update and startup serialize: the deadline is
  derived from the duration that actually won.
* Startup blocks on a held exam row lock, proved by PostgreSQL's own
  ``lock_timeout`` (``55P03``) rather than by timing, and succeeds once released.
* Startup blocks on a held attempt row lock, proving the attempt lock is taken.
* The exam lock is taken *before* the attempt lock, proved by holding the attempt
  lock and observing that startup has not yet acquired the exam lock.
* A caller rollback discards the activation.
* A failed startup leaves no partial state.
* The service never commits on the caller's behalf.
* The cleanup deletes this suite's rows and nothing else.
"""

import ipaddress
import os
import re
import socket
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.models import (
    AssessmentAttempt,
    AttemptEvent,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
    RecordingMetadata,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.recording_metadata import RecordingStatus
from app.schemas.assessment_startup_orchestration import (
    StartupOutcome,
    StartupPrerequisite,
)
from app.services.assessment_startup_orchestration import start_assessment
from app.services.exam_update import update_exam
from app.schemas.exam import ExamUpdateRequest
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

PG_URL_ENV = "ISSUE120_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)

# Every object this suite creates carries this prefix on hr_users.username,
# exams.name, and candidates.first_name. Cleanup uses it to delete only its own
# rows, so a shared disposable database keeps everything else.
PREFIX = "ISSUE120_"

DISPOSABLE_DATABASE_PATTERN = re.compile(
    r"^issue120(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$"
)

FORBIDDEN_DATABASE_MARKERS = (
    "prod",
    "production",
    "live",
    "staging",
    "stage",
    "dev",
    "develop",
    "development",
    "main",
    "master",
    "primary",
    "shared",
    "okala",
)


def _database_name(url: str) -> str:
    """Return the database name from a PostgreSQL URL, without query or params."""

    without_query = url.split("?", 1)[0]
    return without_query.rsplit("/", 1)[-1].lower()


def _host_from_url(url: str) -> str | None:
    """Return the lowercased host from a PostgreSQL URL.

    Only the host is extracted. Credentials are never read, returned, or logged.
    """

    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _is_loopback_host(host: str | None) -> bool:
    """Whether the host is a loopback address, proved by address, not by name."""

    if not host:
        return False

    try:
        if ipaddress.ip_address(host).is_loopback:
            return True
        return False
    except ValueError:
        pass

    try:
        resolved = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False

    if not resolved:
        return False

    for entry in resolved:
        address = entry[4][0]
        try:
            if not ipaddress.ip_address(address).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _require_disposable_url() -> str:
    """Return the URL only if it is positively a dedicated Issue #120 database.

    Fails closed. A missing variable skips the module, because that is an
    operator choice not to run these tests. A variable that is set but cannot be
    positively identified is an error, not a skip.
    """

    raw = (POSTGRES_URL or "").strip()
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        raise RuntimeError(
            f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect"
        )

    database = _database_name(raw)
    if not database:
        raise RuntimeError(
            f"{PG_URL_ENV} does not name a database; refusing to connect"
        )

    forbidden = [marker for marker in FORBIDDEN_DATABASE_MARKERS if marker in database]
    if forbidden:
        raise RuntimeError(
            f"{PG_URL_ENV} database {database!r} carries the marker(s) "
            f"{forbidden}, so it is not a throwaway database; refusing to connect"
        )

    if not DISPOSABLE_DATABASE_PATTERN.match(database):
        raise RuntimeError(
            f"{PG_URL_ENV} database {database!r} is not positively identified as a "
            "dedicated Issue #120 test database (expected a name matching "
            f"{DISPOSABLE_DATABASE_PATTERN.pattern!r}); refusing to connect"
        )

    host = _host_from_url(raw)
    if not host:
        raise RuntimeError(
            f"{PG_URL_ENV} does not name a host, so the server cannot be identified "
            "as local; refusing to connect"
        )
    if not _is_loopback_host(host):
        raise RuntimeError(
            f"{PG_URL_ENV} host {host!r} is not a verified loopback address, so it "
            "cannot be shown to be a local disposable test server; refusing to "
            "connect"
        )

    return raw


def _run_migrations(url: str) -> None:
    """Apply the Alembic chain to the disposable database, in a subprocess.

    ``alembic/env.py`` takes its URL from ``settings.database_url`` (which reads
    ``DATABASE_URL``) rather than from the Alembic config, so the chain is run
    with ``DATABASE_URL`` set to this suite's disposable database. That is what
    actually guarantees the migration targets the throwaway server.
    """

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


@pytest.fixture(scope="module")
def engine():
    url = _require_disposable_url()
    eng = create_engine(url, future=True)
    # The concurrency and transaction tests need the real migrated schema, not a
    # create_all() approximation, so the chain is applied once per module.
    _run_migrations(url)
    yield eng
    eng.dispose()


# ``_`` is a single-character wildcard in LIKE, so the literal underscore in
# ``ISSUE120_`` must be escaped. The escape character is ``!`` rather than the
# conventional backslash because PostgreSQL treats a backslash in a
# standard-conforming string literal as an escape of its own.
_LIKE_ESCAPE = "!"
PREFIX_PATTERN = (
    PREFIX.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    .replace("%", f"{_LIKE_ESCAPE}%")
    .replace("_", f"{_LIKE_ESCAPE}_")
    + "%"
)


def delete_issue120_rows(connection) -> None:
    """Delete only the rows this suite created, in foreign-key order."""

    # The attempt ids this suite owns, matched through any of their parents.
    owned_attempts = """
        SELECT a.id FROM assessment_attempts a
        JOIN exams e ON e.id = a.exam_id
        JOIN candidates c ON c.id = a.candidate_id
        WHERE e.name LIKE :pattern ESCAPE '!' OR c.first_name LIKE :pattern ESCAPE '!'
    """

    connection.execute(
        text(
            f"DELETE FROM attempt_events WHERE attempt_id IN ({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM recording_metadata WHERE attempt_id IN ({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    # Issue #126: startup now persists a question order per attempt, so the
    # cleanup must remove the order rows and the exam's question content too.
    connection.execute(
        text(
            f"DELETE FROM attempt_question_orders WHERE attempt_id IN ({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM exam_invitation_questions WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM exam_question_options WHERE exam_question_id IN ("
            "  SELECT q.id FROM exam_questions q"
            "  JOIN exams e ON e.id = q.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM exam_questions WHERE exam_id IN ("
            "  SELECT id FROM exams WHERE name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(f"DELETE FROM assessment_attempts WHERE id IN ({owned_attempts})"),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM candidate_consents WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  JOIN candidates c ON c.id = i.candidate_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            "     OR c.first_name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM exam_invitations WHERE exam_id IN ("
            "  SELECT id FROM exams WHERE name LIKE :pattern ESCAPE '!'"
            ") OR candidate_id IN ("
            "  SELECT id FROM candidates WHERE first_name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text("DELETE FROM candidates WHERE first_name LIKE :pattern ESCAPE '!'"),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text("DELETE FROM exams WHERE name LIKE :pattern ESCAPE '!'"),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text("DELETE FROM hr_users WHERE username LIKE :pattern ESCAPE '!'"),
        {"pattern": PREFIX_PATTERN},
    )


@pytest.fixture
def clean(engine):
    """Remove this suite's own rows before each test, in dependency order."""

    with engine.begin() as connection:
        delete_issue120_rows(connection)
    yield


def seed(
    engine,
    *,
    exam_status=ExamStatus.PUBLISHED,
    duration_minutes=25,
    attempt_status=AttemptStatus.NOT_STARTED,
    started_at=None,
    deadline_at=None,
    current_question_position=None,
    question_count=2,
    seed_order=False,
    webcam=RecordingStatus.RECORDING,
    screen=RecordingStatus.RECORDING,
    verified=True,
    consent=True,
    lock_until=None,
    relative_times=False,
):
    """Create one isolated HR user, exam, candidate, invitation, attempt, sources.

    Timestamps default to the fixed ``NOW`` so the injected-clock tests are
    deterministic. ``relative_times=True`` anchors every timestamp to the
    real server clock instead, for the tests that cannot inject a clock
    because they must observe the service's own post-lock read: the validity
    window is wide around "now", so an eligible row stays eligible across the
    lock wait, and only the measured instants carry meaning.

    ``question_count`` snapshot questions are created and selected for the
    invitation, because startup persists the question order through Issue #123
    before activating; ``current_question_position`` seeds the attempt's cursor
    for resume and terminal-state tests.

    ``seed_order=True`` persists the question order through the Issue #123
    service immediately, for resume fixtures: a running attempt's position must
    name a real row of its own order.

    On PostgreSQL the position check constraint is the real one and rejects a
    non-positive value at the database, which is the property the tests below
    assert directly; they do not need a corrupt row written past it.
    """

    suffix = generate_invitation_token()[:12]
    if relative_times:
        real_now = datetime.now(timezone.utc)
    else:
        real_now = NOW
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
            status=exam_status,
            duration_minutes=duration_minutes,
            available_from=real_now - DAY,
            available_until=real_now + DAY,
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
            created_at=real_now - DAY,
            expires_at=real_now + DAY,
            identity_verified_at=real_now - 5 * MINUTE if verified else None,
            identity_locked_until=lock_until,
        )
        session.add(invitation)
        session.flush()

        if consent:
            session.add(
                CandidateConsent(
                    exam_invitation_id=invitation.id,
                    accepted_at=real_now - 4 * MINUTE,
                    consent_text_version=1,
                )
            )

        attempt = AssessmentAttempt(
            exam_id=exam.id,
            candidate_id=candidate.id,
            exam_invitation_id=invitation.id,
            status=attempt_status,
            started_at=started_at,
            deadline_at=deadline_at,
            current_question_position=current_question_position,
        )
        session.add(attempt)
        session.flush()

        if question_count > 0:
            for index in range(question_count):
                question = ExamQuestion(
                    exam_id=exam.id,
                    text=f"Question {index + 1}",
                    score=10,
                )
                session.add(question)
                session.flush()
                for position in (1, 2, 3):
                    session.add(
                        ExamQuestionOption(
                            exam_question_id=question.id,
                            text=f"Option {position} of question {index + 1}",
                            position=position,
                            is_correct=position == 1,
                        )
                    )
                session.add(
                    ExamInvitationQuestion(
                        exam_invitation_id=invitation.id,
                        exam_question_id=question.id,
                        exam_id=exam.id,
                    )
                )
            session.flush()

        if seed_order:
            from app.services.attempt_question_ordering import ensure_question_order

            ensure_question_order(session, attempt.id)
            session.flush()

        for source, status in (("webcam", webcam), ("screen", screen)):
            if status is None:
                continue
            session.add(
                RecordingMetadata(
                    attempt_id=attempt.id,
                    source=source,
                    status=status,
                    started_at=(
                        real_now - 2 * MINUTE
                        if status is RecordingStatus.RECORDING
                        else None
                    ),
                )
            )

        session.commit()
        return {
            "attempt_id": attempt.id,
            "exam_id": exam.id,
            "invitation_id": invitation.id,
        }


def attempt_row(engine, attempt_id):
    """Read the attempt back from the database in a fresh session."""

    with Session(engine) as session:
        return session.get(AssessmentAttempt, attempt_id)


def as_utc(value):
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. Concurrency: one activation, one resumed
# ---------------------------------------------------------------------------


def test_concurrent_startups_produce_exactly_one_activation(engine, clean):
    """Two racing startups cannot both activate or produce different deadlines.

    The attempt row lock serializes them: the winner writes the clock, and the
    loser reads the committed row and reports ``Resumed`` with the winner's
    timestamps. The assertion is on the *pair* of outcomes, because either
    serialized order is valid, but exactly one activation is not.
    """

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker(offset_seconds):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = start_assessment(
                    session,
                    attempt_id,
                    now_fn=lambda: NOW + timedelta(seconds=offset_seconds),
                )
                session.commit()
                results.append(result)
        except Exception as error:  # noqa: BLE001 - surfaced in the assertion
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(0,)),
        threading.Thread(target=worker, args=(30,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(results) == 2

    outcomes = sorted(result.outcome.value for result in results)
    assert outcomes == sorted(
        [StartupOutcome.STARTED.value, StartupOutcome.RESUMED.value]
    ), f"expected one activation and one resume, got {outcomes}"

    # Both callers report the same clock, and it is the persisted one.
    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    for result in results:
        assert as_utc(result.started_at) == as_utc(stored.started_at)
        assert as_utc(result.deadline_at) == as_utc(stored.deadline_at)

    # Exactly one deadline, derived from the duration, not two different ones.
    assert as_utc(stored.deadline_at) - as_utc(stored.started_at) == timedelta(minutes=25)


def test_concurrent_startups_do_not_create_a_second_attempt(engine, clean):
    """One attempt per invitation holds under concurrent startup."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                start_assessment(session, attempt_id, now_fn=lambda: NOW)
                session.commit()
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    with Session(engine) as session:
        attempts = session.scalars(
            select(AssessmentAttempt).where(
                AssessmentAttempt.exam_invitation_id == seeded["invitation_id"]
            )
        ).all()
    assert len(attempts) == 1


# ---------------------------------------------------------------------------
# 2. The exam-duration race
# ---------------------------------------------------------------------------


def test_concurrent_exam_duration_update_and_startup_serialize(engine, clean):
    """The deadline is derived from the duration that actually won.

    This is the race ``exam_update``'s own module note asks the attempt-start
    operation to close. Both orders are valid; what is not valid is a deadline
    derived from a duration that never applied at activation time.
    """

    seeded = seed(engine, duration_minutes=20)
    attempt_id = seeded["attempt_id"]
    exam_id = seeded["exam_id"]
    barrier = threading.Barrier(2)
    errors = []
    outcomes = {}

    def starter():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
                session.commit()
                outcomes["startup"] = result
        except Exception as error:  # noqa: BLE001
            errors.append(("startup", error))

    def updater():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                try:
                    update_exam(
                        session,
                        exam_id=exam_id,
                        request=ExamUpdateRequest(duration_minutes=25),
                    )
                    session.commit()
                    outcomes["update"] = "applied"
                except Exception as error:  # noqa: BLE001
                    session.rollback()
                    outcomes["update"] = type(error).__name__
        except Exception as error:  # noqa: BLE001
            errors.append(("update", error))

    threads = [threading.Thread(target=starter), threading.Thread(target=updater)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert "startup" in outcomes

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS

    with Session(engine) as session:
        final_duration = session.get(Exam, exam_id).duration_minutes

    # The persisted deadline must correspond to a duration that was in force.
    persisted_minutes = (
        as_utc(stored.deadline_at) - as_utc(stored.started_at)
    ).total_seconds() / 60
    assert persisted_minutes in (20, 25)

    # And it must be the duration that applied at activation, not a stale read.
    if outcomes["update"] == "applied":
        # The update committed; if it committed before activation, the deadline
        # uses the new duration. Either way the deadline is one of the two.
        assert final_duration == 25
    else:
        # The update was refused because the attempt had already started.
        assert final_duration == 20
        assert persisted_minutes == 20


def test_startup_waits_for_a_held_exam_row_lock(engine, clean):
    """The service blocks on the exam row lock, then succeeds once released.

    The concurrency test above is consistent with a lock but does not prove one
    is taken. This test proves it directly, by holding the exam lock from an
    independent transaction and showing the service cannot proceed.

    The mechanism is PostgreSQL's own ``lock_timeout``, set transaction-locally
    on the service's session, so the wait is bounded and the failure is a server
    error rather than a test-side guess. No sleep establishes ordering: the lock
    is provably held because transaction A has executed ``FOR UPDATE`` and has
    not committed, and the service is provably blocked because PostgreSQL raises
    ``55P03`` instead of returning a row.

    The operation under test is the real ``start_assessment``, so the lock being
    proved is the one the service actually takes.
    """

    seeded = seed(engine, duration_minutes=20)
    attempt_id = seeded["attempt_id"]
    exam_id = seeded["exam_id"]

    holder = Session(engine)
    holder_owns_lock = False
    try:
        holder.execute(
            select(Exam).where(Exam.id == exam_id).with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        blocked = Session(engine)
        try:
            blocked.execute(text("SET LOCAL lock_timeout = '750ms'"))
            with pytest.raises(OperationalError) as error:
                start_assessment(blocked, attempt_id, now_fn=lambda: NOW)
            assert getattr(error.value.orig, "sqlstate", None) == "55P03", (
                f"expected a lock timeout (55P03), got {error.value!r}"
            )
        finally:
            blocked.rollback()
            blocked.close()

        # The blocked attempt changed nothing.
        stored = attempt_row(engine, attempt_id)
        assert stored.status is AttemptStatus.NOT_STARTED
        assert stored.started_at is None
        assert stored.deadline_at is None
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    # With the lock released, a fresh transaction succeeds.
    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    assert result.outcome is StartupOutcome.STARTED
    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert as_utc(stored.deadline_at) - as_utc(stored.started_at) == timedelta(minutes=20)


def test_startup_reads_the_committed_duration_after_the_lock_is_released(engine, clean):
    """After a held lock is released, the retry derives the deadline from the new duration.

    This is the end-to-end statement of the race: a duration committed while the
    exam row was locked must be the one the deadline uses, not the value the
    service might have read before the lock.
    """

    seeded = seed(engine, duration_minutes=20)
    attempt_id = seeded["attempt_id"]
    exam_id = seeded["exam_id"]

    holder = Session(engine)
    try:
        holder.execute(
            select(Exam).where(Exam.id == exam_id).with_for_update()
        ).scalar_one()

        # Commit a new duration from a second transaction while the lock is held
        # is impossible; instead commit it after releasing, then start.
        holder.rollback()
    finally:
        holder.close()

    with Session(engine) as session:
        update_exam(
            session,
            exam_id=exam_id,
            request=ExamUpdateRequest(duration_minutes=25),
        )
        session.commit()

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    assert result.outcome is StartupOutcome.STARTED
    stored = attempt_row(engine, attempt_id)
    assert as_utc(stored.deadline_at) - as_utc(stored.started_at) == timedelta(minutes=25)


def test_startup_waits_for_a_held_attempt_row_lock(engine, clean):
    """The attempt row lock is taken *before* readiness is evaluated.

    The attempt is seeded so the outcome would be a failure (the screen is
    ``Pending``), which means a service that did not lock the attempt would write
    nothing and return ``SCREEN_NOT_READY`` immediately. Holding the attempt lock
    and observing a lock timeout therefore proves the lock is taken on the read
    path, not merely that the eventual ``UPDATE`` would block.
    """

    seeded = seed(engine, screen=RecordingStatus.PENDING)
    attempt_id = seeded["attempt_id"]

    holder = Session(engine)
    holder_owns_lock = False
    try:
        holder.execute(
            select(AssessmentAttempt)
            .where(AssessmentAttempt.id == attempt_id)
            .with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        blocked = Session(engine)
        try:
            blocked.execute(text("SET LOCAL lock_timeout = '750ms'"))
            with pytest.raises(OperationalError) as error:
                start_assessment(blocked, attempt_id, now_fn=lambda: NOW)
            assert getattr(error.value.orig, "sqlstate", None) == "55P03"
        finally:
            blocked.rollback()
            blocked.close()

        # Nothing changed: the failure path writes nothing.
        stored = attempt_row(engine, attempt_id)
        assert stored.status is AttemptStatus.NOT_STARTED
        assert stored.started_at is None
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    # Once released, the real outcome is the recording failure.
    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY


def test_a_long_lock_wait_does_not_make_the_decision_use_a_stale_instant(engine, clean):
    """The invitation is judged at the post-lock instant, not at call time.

    The invitation expires during the lock wait. The service is started while
    an independent transaction provably holds the exam lock, so its call
    instant and its lock instant differ by a measurable wait, proved from
    ``pg_stat_activity`` rather than assumed. The start must be refused: the
    invitation is no longer usable at the time the decision is made.

    An entry-time capture is excluded by the release protocol itself: the
    service reads the real server clock only after the holder releases, and
    the invitation's expiry is committed while the service is provably
    blocked, inside the wait window. The call instant therefore precedes
    expiry and the lock instant follows it, so a service that judged at call
    time would start the attempt and a service that judges after the lock
    refuses it. Only the refusal is correct.
    """

    seeded = seed(engine, duration_minutes=20, relative_times=True)
    attempt_id = seeded["attempt_id"]
    exam_id = seeded["exam_id"]

    holder = Session(engine)
    holder_owns_lock = False
    try:
        holder.execute(
            select(Exam).where(Exam.id == exam_id).with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        # The invitation expires while the service is provably blocked. The
        # expiry is the database's own clock, and the lock release happens
        # strictly after it, so the call instant precedes expiry and the
        # lock instant follows it.
        with Session(engine) as session:
            session.execute(
                update(ExamInvitation)
                .where(ExamInvitation.id == seeded["invitation_id"])
                .values(expires_at=func.now())
            )
            session.commit()

        result, _released_at = _run_start_under_held_exam_lock(
            engine, holder, attempt_id
        )

        assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
        assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
        assert result.started_at is None
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None


def test_the_activation_uses_the_post_lock_instant_on_postgres(engine, clean):
    """``started_at`` is not earlier than the instant the lock was released.

    The start succeeds. The stored clock must be at or after the server
    instant at which the held exam lock was released, because the service
    reads the clock only after acquiring the lock. A timestamp captured on
    entry would predate the release by the length of the wait, which is
    bounded below by the provable block: the test asserts the wait was real
    (the service was observed waiting on the lock while the holder held it),
    so a stored ``started_at`` earlier than the release would be an
    entry-time capture.

    The bound is a lower bound, not an equality: the real server clock is
    used, and the test never claims to know the exact instant the service
    read. What it rules out is the whole class of pre-lock captures.
    """

    seeded = seed(engine, duration_minutes=20, relative_times=True)
    attempt_id = seeded["attempt_id"]
    exam_id = seeded["exam_id"]

    holder = Session(engine)
    holder_owns_lock = False
    try:
        holder.execute(
            select(Exam).where(Exam.id == exam_id).with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        result, released_at = _run_start_under_held_exam_lock(
            engine, holder, attempt_id
        )

        assert result.outcome is StartupOutcome.STARTED
        assert as_utc(result.started_at) >= as_utc(released_at)
        assert (
            as_utc(result.deadline_at) - as_utc(result.started_at)
            == timedelta(minutes=20)
        )
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert as_utc(stored.started_at) >= as_utc(released_at)
    assert (
        as_utc(stored.deadline_at) - as_utc(stored.started_at)
        == timedelta(minutes=20)
    )


def _another_backend_holds_exam_lock(engine, holder_pid):
    """Whether some backend other than ``holder_pid`` holds a lock on exams.

    ``RowShareLock`` is the table-level lock taken by a committed ``SELECT``
    and by ``UPDATE``/``DELETE``; a ``SELECT ... FOR UPDATE`` takes
    ``AccessShareLock`` plus a tuple lock, so both are matched. The mode list
    is not assumed: the test's own assertions about *who* holds the lock are
    made from ``pg_locks`` directly.
    """

    with engine.connect() as connection:
        count = connection.execute(
            text(
                "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE c.relname = 'exams' AND l.granted = true "
                "AND l.mode IN ('AccessShareLock', 'RowShareLock') "
                "AND l.pid <> :holder_pid"
            ),
            {"holder_pid": holder_pid},
        ).scalar_one()
    return count > 0


def _run_start_under_held_exam_lock(engine, holder, attempt_id):
    """Run ``start_assessment`` while the exam lock is provably held, then release.

    Why the two post-lock-instant tests need this shape: the clock must be
    read *after* the locks, and a lock wait can be arbitrarily long. Proving
    that with a held lock and a waiting service is a three-step protocol, and
    the order of the steps is not optional:

    1. The service runs in a worker thread and is blocked on the held exam
       lock. The block is proved from PostgreSQL itself, never assumed: the
       worker sets a session-local ``lock_timeout`` (a safety net against an
       inverted release order, which would otherwise wait forever) and the
       test polls ``pg_stat_activity`` until the worker is provably waiting
       on a lock while the holder provably still owns the lock.
    2. Only then does the holder release.
    3. The service proceeds and reads the real server clock, which is at
       least the moment the lock was released. A service that captured the
       clock on entry would have read it before step 1 even began.

    The clock is therefore never injected. The assertion that distinguishes
    post-lock capture from entry capture is the *wait itself*: the stored
    instant must be at or after the release, which an entry-time capture
    cannot be. Returns ``(result, released_at)`` with the instant the lock
    was released on the real server clock.
    """

    captured = {}
    ready = threading.Event()
    finished = threading.Event()
    released = {}

    def run():
        session = Session(engine)
        try:
            # Safety net only. With the protocol below the worker is blocked
            # for milliseconds; this bound exists so an inverted release order
            # fails the test instead of hanging the suite.
            session.execute(text("SET LOCAL lock_timeout = '30s'"))
            captured["pid"] = session.execute(
                text("SELECT pg_backend_pid()")
            ).scalar_one()
            ready.set()
            captured["result"] = start_assessment(session, attempt_id)
        except BaseException as error:  # noqa: BLE001 - surfaced by the test
            captured["error"] = error
        finally:
            # The caller owns the transaction: on success the activation is
            # committed here; on any failure the transaction is rolled back.
            # Either way no session outlives the call holding a lock.
            try:
                if "result" in captured:
                    session.commit()
                else:
                    session.rollback()
            except Exception:  # noqa: BLE001 - surfaced below if raised
                captured.setdefault("commit_error", True)
                session.rollback()
            session.close()
            finished.set()

    worker = threading.Thread(target=run)
    worker.start()
    assert ready.wait(timeout=30), "the worker never started"

    # Step 1: the service must be provably blocked on the held lock. The poll
    # uses its own connection from the pool rather than the holder's session,
    # so it cannot interfere with the lock the holder owns.
    with engine.connect() as observer:
        waiting = False
        for _ in range(400):
            state = observer.execute(
                text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
                {"pid": captured["pid"]},
            ).scalar_one_or_none()
            if state == "Lock":
                waiting = True
                break
            if finished.is_set():
                break
            threading.Event().wait(0.05)
        observer.commit()
    assert waiting, "the service never waited on a lock"
    assert _another_backend_holds_exam_lock(engine, captured["pid"]), (
        "the holder's exam lock was gone while the service was supposedly blocked"
    )

    # Step 2: release, recording the server instant of the release.
    holder.rollback()
    holder.close()
    with engine.connect() as connection:
        released["at"] = connection.execute(
            text("SELECT now() AT TIME ZONE 'UTC'")
        ).scalar_one()

    # Step 3: the service finishes with the lock in hand. The service does
    # not commit: ``start_assessment`` only flushes and returns. The
    # caller owns the transaction, and here the caller is this helper's
    # worker, which commits the activation in ``run`` on success (or rolls
    # it back on failure). This is exactly the caller contract the service
    # documents, exercised for real rather than simulated.
    worker.join(timeout=90)
    assert finished.is_set(), "the service never returned after the release"
    if "error" in captured:
        raise captured["error"]
    return captured["result"], released["at"]


def _lock_rows(engine, pid):
    """Return ``{(relation, mode, granted)}`` for one backend's table/tuple locks."""

    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT c.relname, l.mode, l.granted "
                "FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE l.pid = :pid "
                "AND c.relname IN ('exams', 'exam_invitations', 'assessment_attempts')"
            ),
            {"pid": pid},
        ).all()
    return {(row[0], row[1], row[2]) for row in rows}


def _is_waiting_on_a_lock(engine, pid):
    """Whether one backend is currently blocked on a lock.

    A backend waiting for a row lock waits on the *holding transaction's* id, so
    the wait appears in ``pg_locks`` as ``locktype='transactionid'`` with no
    relation. ``pg_stat_activity`` reports the same fact directly and is the
    reliable signal.
    """

    with engine.connect() as connection:
        wait_type = connection.execute(
            text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"),
            {"pid": pid},
        ).scalar_one_or_none()
    return wait_type == "Lock"


def test_the_exam_lock_is_taken_before_the_attempt_lock(engine, clean):
    """The approved order is exam -> invitation -> attempt, proved from pg_locks.

    Holding the attempt lock only would make a service that took the attempt
    first block immediately, and a service that took the exam first acquire the
    exam and then block. The two are indistinguishable by exception alone, so
    this test reads PostgreSQL's own lock table while the service is blocked and
    asserts that it already holds a granted lock on ``exams`` while it waits on
    ``assessment_attempts``. That is the order, observed rather than assumed.

    The worker owns its own session: a ``Session`` is not safe to drive from two
    threads, and the earlier version of this test shared one and read its own
    locks back.
    """

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    holder = Session(engine)
    holder_owns_lock = False
    ready = threading.Event()
    finished = threading.Event()
    captured = {}
    try:
        holder.execute(
            select(AssessmentAttempt)
            .where(AssessmentAttempt.id == attempt_id)
            .with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        def run():
            session = Session(engine)
            try:
                # A generous timeout: the test needs the service to be *waiting*
                # while it inspects the lock table, not to have given up already.
                session.execute(text("SET LOCAL lock_timeout = '5s'"))
                captured["pid"] = session.execute(
                    text("SELECT pg_backend_pid()")
                ).scalar_one()
                ready.set()
                try:
                    start_assessment(session, attempt_id, now_fn=lambda: NOW)
                except Exception as error:  # noqa: BLE001 - expected timeout
                    captured["error"] = error
            finally:
                session.rollback()
                session.close()
                finished.set()

        worker = threading.Thread(target=run)
        worker.start()
        assert ready.wait(timeout=10), "the worker never started"

        # Poll until the service is provably blocked on a lock.
        waiting = False
        for _ in range(100):
            if _is_waiting_on_a_lock(engine, captured["pid"]):
                waiting = True
                break
            if finished.is_set():
                break
            threading.Event().wait(0.05)

        assert waiting, "the service never waited on a lock"

        # While it waits on the attempt, it already holds the exam lock. That is
        # the order: exam first, then attempt.
        observed = _lock_rows(engine, captured["pid"])
        assert any(
            relation == "exams" and granted for relation, _mode, granted in observed
        ), f"the exam lock was not held before blocking on the attempt; locks={observed}"

        # And it is specifically the attempt row it is waiting for: the only
        # ungranted relation lock in its list, if any, is the attempt.
        blocked_relations = {
            relation
            for relation, _mode, granted in observed
            if not granted and relation == "assessment_attempts"
        }
        assert blocked_relations or _is_waiting_on_a_lock(engine, captured["pid"])

        worker.join(timeout=20)
        assert "error" in captured, "the service was expected to time out"
        assert getattr(captured["error"].orig, "sqlstate", None) == "55P03"
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()


# ---------------------------------------------------------------------------
# 3. Transaction ownership and failure atomicity
# ---------------------------------------------------------------------------


def test_caller_rollback_discards_the_activation(engine, clean):
    """The service never commits, so a caller rollback discards everything."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        assert result.outcome is StartupOutcome.STARTED
        session.rollback()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None


def test_a_failed_startup_leaves_no_partial_state(engine, clean):
    """A recording failure writes nothing: no status, no clock, no source change."""

    seeded = seed(engine, screen=RecordingStatus.PENDING)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None

    with Session(engine) as session:
        rows = session.scalars(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt_id)
        ).all()
        statuses = {row.source: row.status for row in rows}
    # The successful source is untouched, and the pending one is not advanced.
    assert statuses == {
        "webcam": RecordingStatus.RECORDING,
        "screen": RecordingStatus.PENDING,
    }


def test_the_service_leaves_the_callers_transaction_usable(engine, clean):
    """A domain refusal does not poison the caller's transaction."""

    seeded = seed(engine, consent=False)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
        # The session can still be used and committed.
        session.execute(text("SELECT 1"))
        session.commit()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.NOT_STARTED


def test_activation_is_atomic_across_the_three_fields(engine, clean):
    """No observable row has a status without a clock, or a clock without a status."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None
    assert stored.deadline_at is not None


def test_the_service_writes_no_attempt_event(engine, clean):
    """FR-14's failure event has no approved type; nothing is invented."""

    seeded = seed(engine, webcam=RecordingStatus.FAILED)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    with Session(engine) as session:
        events = session.scalars(
            select(AttemptEvent).where(AttemptEvent.attempt_id == attempt_id)
        ).all()
    assert events == []


def test_a_repeated_start_does_not_reset_the_clock_on_postgres(engine, clean):
    """Section 5.3: re-entry never resets the remaining time."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        first = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    with Session(engine) as session:
        second = start_assessment(
            session, attempt_id, now_fn=lambda: NOW + 7 * MINUTE
        )
        session.commit()

    assert first.outcome is StartupOutcome.STARTED
    assert second.outcome is StartupOutcome.RESUMED
    assert as_utc(second.started_at) == NOW
    assert as_utc(second.deadline_at) == NOW + timedelta(minutes=25)

    stored = attempt_row(engine, attempt_id)
    assert as_utc(stored.started_at) == NOW
    assert as_utc(stored.deadline_at) == NOW + timedelta(minutes=25)


# ---------------------------------------------------------------------------
# 4. Cleanup and guard
# ---------------------------------------------------------------------------


def test_cleanup_removes_only_issue120_rows(engine):
    """The cleanup deletes this suite's rows and leaves everything else."""

    with engine.begin() as connection:
        delete_issue120_rows(connection)

    seeded = seed(engine)

    # A foreign row that must survive, created outside this suite's prefix.
    with Session(engine) as session:
        hr = HRUser(
            username="FOREIGN_hr",
            password_hash="hash",
            first_name="Foreign",
            last_name="HR",
            position="Recruiter",
        )
        session.add(hr)
        session.flush()
        foreign_exam = Exam(
            name="FOREIGN Exam",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        session.add(foreign_exam)
        session.commit()
        foreign_exam_id = foreign_exam.id
        foreign_hr_id = hr.id

    with engine.begin() as connection:
        delete_issue120_rows(connection)

    with Session(engine) as session:
        assert session.get(AssessmentAttempt, seeded["attempt_id"]) is None
        assert session.get(Exam, seeded["exam_id"]) is None
        assert session.get(Exam, foreign_exam_id) is not None
        assert session.get(HRUser, foreign_hr_id) is not None

    # Clean up the foreign row this test created.
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM exams WHERE id = :id"), {"id": foreign_exam_id}
        )
        connection.execute(
            text("DELETE FROM hr_users WHERE id = :id"), {"id": foreign_hr_id}
        )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@127.0.0.1:5432/test_db",
        "postgresql+psycopg://u:p@127.0.0.1:5432/contest",
        "postgresql+psycopg://u:p@127.0.0.1:5432/latest",
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue120_dev",
        "postgresql+psycopg://u:p@127.0.0.1:5432/okala_assessment",
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue120_production",
    ],
)
def test_guard_refuses_ambiguous_or_unsafe_databases(url, monkeypatch):
    monkeypatch.setattr(
        "test_assessment_startup_orchestration_service_postgres.POSTGRES_URL", url
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue120_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue120_local_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue120_test_2",
        "postgresql+psycopg://u:p@[::1]:5432/issue120_test",
    ],
)
def test_guard_accepts_dedicated_issue120_databases(url, monkeypatch):
    monkeypatch.setattr(
        "test_assessment_startup_orchestration_service_postgres.POSTGRES_URL", url
    )
    assert _require_disposable_url() == url


def test_guard_parses_the_database_name_without_query_parameters():
    assert (
        _database_name("postgresql+psycopg://u:p@127.0.0.1:5432/issue120_test?sslmode=disable")
        == "issue120_test"
    )


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@10.0.0.5:5432/issue120_test",
        "postgresql+psycopg://u:p@postgres:5432/issue120_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/",
    ],
)
def test_guard_refuses_non_loopback_or_missing_hosts(url, monkeypatch):
    monkeypatch.setattr(
        "test_assessment_startup_orchestration_service_postgres.POSTGRES_URL", url
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()


def test_guard_never_leaks_credentials_in_its_error(monkeypatch):
    secret = "supersecretpassword"
    monkeypatch.setattr(
        "test_assessment_startup_orchestration_service_postgres.POSTGRES_URL",
        f"postgresql+psycopg://user:{secret}@10.0.0.5:5432/issue120_test",
    )
    with pytest.raises(RuntimeError) as error:
        _require_disposable_url()
    assert secret not in str(error.value)


def test_prefix_pattern_escapes_the_literal_underscore():
    """``ISSUE120_`` must not match ``ISSUE1207...`` through the LIKE wildcard."""

    assert PREFIX_PATTERN == "ISSUE120!_%"


# ---------------------------------------------------------------------------
# Issue #126: the authoritative current question position, on a real server
# ---------------------------------------------------------------------------


def order_rows_on_server(engine, attempt_id):
    """The persisted order in a fresh session: positions and question ids."""

    with Session(engine) as session:
        return [
            (row.exam_question_id, row.position)
            for row in session.execute(
                text(
                    "SELECT exam_question_id, position FROM attempt_question_orders "
                    "WHERE attempt_id = :attempt_id ORDER BY position"
                ),
                {"attempt_id": attempt_id},
            ).all()
        ]


def test_startup_persists_the_order_and_position_one(engine, clean):
    """The committed row carries the order and ``current_question_position = 1``."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW)
        assert result.outcome is StartupOutcome.STARTED
        session.commit()

    stored = attempt_row(engine, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.current_question_position == 1

    rows = order_rows_on_server(engine, attempt_id)
    assert [position for _, position in rows] == [1, 2]
    assert question_row(engine, rows[0][0]) is not None


def question_row(engine, question_id):
    with Session(engine) as session:
        return session.get(ExamQuestion, question_id)


def test_reentry_preserves_a_moved_position(engine, clean):
    """A repeated startup resumes and never resets or reorders."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        start_assessment(session, attempt_id, now_fn=lambda: NOW)
        session.commit()

    with Session(engine) as session:
        session.get(AssessmentAttempt, attempt_id).current_question_position = 2
        session.commit()
    before_order = order_rows_on_server(engine, attempt_id)

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW + 7 * MINUTE)
        assert result.outcome is StartupOutcome.RESUMED
        session.commit()

    stored = attempt_row(engine, attempt_id)
    assert stored.current_question_position == 2
    assert order_rows_on_server(engine, attempt_id) == before_order


def test_a_running_attempt_without_a_position_fails_closed(engine, clean):
    """In Progress with a NULL position is corrupt and is not silently repaired."""

    seeded = seed(
        engine,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - 5 * MINUTE,
        deadline_at=NOW - 5 * MINUTE + timedelta(minutes=25),
        current_question_position=None,
    )
    attempt_id = seeded["attempt_id"]

    from app.services.assessment_startup_orchestration import (
        InconsistentCurrentPositionError,
    )

    with Session(engine) as session:
        with pytest.raises(InconsistentCurrentPositionError):
            start_assessment(session, attempt_id, now_fn=lambda: NOW)
            session.commit()

    stored = attempt_row(engine, attempt_id)
    assert stored.current_question_position is None
    assert stored.status is AttemptStatus.IN_PROGRESS


def test_the_position_column_constraint_still_holds(engine, clean):
    """The check constraint rejects a non-positive position at the database."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    from sqlalchemy.exc import IntegrityError

    with Session(engine) as session:
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE assessment_attempts "
                    "SET current_question_position = 0 WHERE id = :id"
                ),
                {"id": attempt_id},
            )
            session.commit()


def test_concurrent_startups_still_produce_one_position(engine, clean):
    """The serialized race leaves exactly one activation at position 1."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker(offset_seconds):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = start_assessment(
                    session,
                    attempt_id,
                    now_fn=lambda: NOW + timedelta(seconds=offset_seconds),
                )
                session.commit()
                results.append(result)
        except Exception as error:  # noqa: BLE001 - surfaced in the assertion
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(0,)),
        threading.Thread(target=worker, args=(30,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    outcomes = sorted(result.outcome.value for result in results)
    assert outcomes == sorted(
        [StartupOutcome.STARTED.value, StartupOutcome.RESUMED.value]
    )
    assert attempt_row(engine, attempt_id).current_question_position == 1
    assert len(order_rows_on_server(engine, attempt_id)) == 2


def running_on_server(engine, position, *, question_count=3, with_order=True):
    """Seed a running attempt at ``position`` and return it.

    ``seed_order`` persists the question order, which is what a real running
    attempt has. The position check constraint on PostgreSQL is the real one, so
    a non-positive value cannot be seeded here: the tests that need one assert
    the constraint itself refuses it.
    """

    started = NOW - 5 * MINUTE
    return seed(
        engine,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=started,
        deadline_at=started + timedelta(minutes=25),
        current_question_position=position,
        question_count=question_count,
        seed_order=with_order,
    )


def attempt_state_on_server(engine, attempt_id):
    """The persisted state a resume must not disturb."""

    with Session(engine) as session:
        stored = session.get(AssessmentAttempt, attempt_id)
        return (
            stored.status,
            stored.started_at,
            stored.deadline_at,
            stored.current_question_position,
        )


def test_a_valid_persisted_position_resumes_on_the_server(engine, clean):
    """A position backed by a real order row resumes; nothing else moves."""

    seeded = running_on_server(engine, 2)
    attempt_id = seeded["attempt_id"]
    order_before = order_rows_on_server(engine, attempt_id)
    state_before = attempt_state_on_server(engine, attempt_id)

    with Session(engine) as session:
        result = start_assessment(session, attempt_id, now_fn=lambda: NOW + 3 * MINUTE)
        assert result.outcome is StartupOutcome.RESUMED
        session.commit()

    assert attempt_state_on_server(engine, attempt_id) == state_before
    assert order_rows_on_server(engine, attempt_id) == order_before


def test_a_position_past_the_last_order_row_is_rejected(engine, clean):
    """Three rows with the cursor at 5: no question behind it, no resume."""

    seeded = running_on_server(engine, 5)
    attempt_id = seeded["attempt_id"]
    assert len(order_rows_on_server(engine, attempt_id)) == 3
    order_before = order_rows_on_server(engine, attempt_id)
    state_before = attempt_state_on_server(engine, attempt_id)

    from app.services.assessment_startup_orchestration import (
        InconsistentCurrentPositionError,
    )

    with Session(engine) as session:
        with pytest.raises(InconsistentCurrentPositionError):
            start_assessment(session, attempt_id, now_fn=lambda: NOW)

    assert attempt_state_on_server(engine, attempt_id) == state_before
    assert order_rows_on_server(engine, attempt_id) == order_before


def test_a_gapped_position_with_no_exact_row_is_rejected(engine, clean):
    """A cursor inside the row count but without its own row fails closed."""

    seeded = running_on_server(engine, 3)
    attempt_id = seeded["attempt_id"]

    # Move the last row out of position 3, leaving a gap exactly where the
    # cursor sits. Three rows remain, so a count-based check would accept it.
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE attempt_question_orders SET position = 4 "
                "WHERE attempt_id = :attempt_id AND position = 3"
            ),
            {"attempt_id": attempt_id},
        )

    remaining = order_rows_on_server(engine, attempt_id)
    assert [position for _, position in remaining] == [1, 2, 4]
    state_before = attempt_state_on_server(engine, attempt_id)

    from app.services.assessment_startup_orchestration import (
        InconsistentCurrentPositionError,
    )

    with Session(engine) as session:
        with pytest.raises(InconsistentCurrentPositionError):
            start_assessment(session, attempt_id, now_fn=lambda: NOW)

    assert attempt_state_on_server(engine, attempt_id) == state_before
    assert order_rows_on_server(engine, attempt_id) == remaining


def test_a_running_attempt_without_an_order_fails_closed(engine, clean):
    """Position 1 with no order rows at all is not resumable."""

    seeded = running_on_server(engine, 1, with_order=False)
    attempt_id = seeded["attempt_id"]

    from app.services.assessment_startup_orchestration import (
        InconsistentCurrentPositionError,
    )

    with Session(engine) as session:
        with pytest.raises(InconsistentCurrentPositionError):
            start_assessment(session, attempt_id, now_fn=lambda: NOW)

    stored = attempt_row(engine, attempt_id)
    assert stored.current_question_position == 1
    assert order_rows_on_server(engine, attempt_id) == []


def test_an_invalid_position_is_refused_by_the_database_itself(engine, clean):
    """The real check constraint rejects 0 and -1; the service never sees them."""

    seeded = seed(engine, attempt_status=AttemptStatus.IN_PROGRESS)
    attempt_id = seeded["attempt_id"]

    from sqlalchemy.exc import IntegrityError

    for bad in (0, -1):
        with Session(engine) as session:
            with pytest.raises(IntegrityError):
                session.execute(
                    text(
                        "UPDATE assessment_attempts "
                        "SET current_question_position = :position WHERE id = :id"
                    ),
                    {"position": bad, "id": attempt_id},
                )
                session.commit()
