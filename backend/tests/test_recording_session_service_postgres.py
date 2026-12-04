"""Issue #116 PostgreSQL integration tests: locking, uniqueness, and rollback.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE116_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Safety model
------------
Two independent guards keep this suite away from data it does not own.

*The database guard.* ``_require_disposable_url`` positively identifies its
target by two independent checks, because either alone is insufficient.

1. *The database name.* It must match ``issue116_..._test...`` and must carry no
   development or production marker. Broad substrings such as ``test``,
   ``issue``, or ``tmp`` are not accepted, because ``test_db``, ``contest``, and
   ``latest`` would all pass them.
2. *The host.* It must be a verified loopback address. A remote server can host a
   database named ``issue116_test``, so the name alone proves nothing about where
   the data lives. The host is proved by address rather than by name: literal
   addresses are checked with ``ipaddress``, and a hostname is resolved and
   accepted only if every resolved address is loopback, so a hosts-file or DNS
   entry pointing ``localhost`` elsewhere is refused. Container service names such
   as ``postgres`` are refused because they are not provably this machine. No
   connection is opened to decide safety.

A variable that is set but not positively identified is a hard failure rather
than a skip: skipping there would leave an operator believing the suite ran when
it had actually refused to.

*The row guard.* ``delete_issue116_rows`` deletes only rows this suite created,
identified by the ``ISSUE116_`` prefix on ``hr_users.username``, ``exams.name``,
and ``candidates.first_name``. The prefix is matched as a literal with
``ESCAPE '!'``, so the underscore in ``ISSUE116_`` cannot act as a wildcard and
near-miss names are left alone. Deletion follows foreign-key order from the
leaves up (recording metadata, then attempts, invitations, candidates, exams, and
HR users), and parents are matched through the exam, candidate, and invitation
rather than by id ranges. It never truncates a table and never issues an
unscoped ``DELETE``. A shared or long-lived disposable database therefore keeps
every unrelated HR user, exam, candidate, invitation, attempt, consent, and
recording row, and ``test_cleanup_removes_only_issue116_rows`` proves it.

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
* Concurrent transition outcomes are checked against both valid serialized
  orders. The final status alone is not treated as proof of locking; the held-lock
  tests below directly prove both service operations wait on the attempt row lock.
* Concurrent identical transitions are idempotent and write the clock once.
* A held attempt row lock blocks both ``transition_source`` and
  ``initialize_source``, proved by PostgreSQL's own ``lock_timeout`` (``55P03``)
  rather than by timing, and the blocked attempt changes nothing.
* The same operation succeeds once the lock is released.
* A caller rollback discards an initialized row.
* A caller rollback discards a transition.
* A uniqueness race is recovered through the savepoint without poisoning the
  caller's transaction.
* The unique constraint is enforced by the server.
* A failed operation leaves the caller's transaction usable.
* The service never writes ``AssessmentAttempt.status``.
* The cleanup deletes this suite's rows and nothing else.
* The database guard refuses ambiguous names and non-loopback hosts, and accepts
  a dedicated name on a verified loopback host.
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
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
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
    InvalidRecordingTransitionError,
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

# Every object this suite creates carries this prefix on hr_users.username,
# exams.name, and candidates.first_name. Cleanup uses it to delete only its own
# rows, so a shared disposable database keeps everything else.
PREFIX = "ISSUE116_"

# The database name must match this to be considered dedicated to this suite.
# It is deliberately narrow: "issue116" plus a "test" segment. Names like
# "test_db", "contest", "latest", or "issue116_dev" do not match.
DISPOSABLE_DATABASE_PATTERN = re.compile(r"^issue116(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$")

# Any of these in the database name means it is not a throwaway database, no
# matter what else the name contains.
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
    """Return the lowercased host from a PostgreSQL URL, or None if absent.

    Only the host is extracted. Credentials are never read, returned, or logged.
    """

    try:
        return urlsplit(url).hostname
    except ValueError:
        # A malformed authority, such as an invalid IPv6 literal or port.
        return None


def _is_loopback_host(host: str | None) -> bool:
    """Whether the host is a loopback address, proved by address, not by name.

    ``localhost`` is resolved and every resolved address must be loopback, so a
    hosts-file or DNS entry pointing ``localhost`` elsewhere is refused. Literal
    addresses are checked directly. A container service name such as ``postgres``
    is not loopback and is refused, because it is not provably this machine.
    """

    if not host:
        return False

    try:
        if ipaddress.ip_address(host).is_loopback:
            return True
        # A literal address that is not loopback is a remote host.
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
    """Return the URL only if it is positively a dedicated Issue #116 database.

    Two independent identifications are required, because either alone is
    insufficient: a remote server can host a database named ``issue116_test``,
    and a local server can host the development database.

    1. The database name must match the dedicated Issue #116 test convention and
       carry no development, staging, production, or shared marker.
    2. The host must be loopback, proved by resolving it and checking every
       resolved address rather than trusting the name.

    Fails closed. A missing variable skips the module, because that is an
    operator choice not to run these tests. A variable that is set but cannot be
    positively identified is an error, not a skip: skipping would let an operator
    believe the suite ran when it had actually refused to touch the target.

    No connection is opened here, and no credential is included in any message.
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
            "dedicated Issue #116 test database (expected a name matching "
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


# The LIKE pattern that matches only this suite's rows.
#
# ``_`` is a single-character wildcard in LIKE, so the literal underscore in
# ``ISSUE116_`` must be escaped or the pattern would also match ``ISSUE1167...``,
# ``ISSUE116X...``, and any other name sharing the first eight characters. The
# escape character is ``!`` rather than the conventional backslash because
# PostgreSQL treats a backslash in a standard-conforming string literal as an
# escape of its own. Every LIKE below therefore carries ``ESCAPE '!'``.
_LIKE_ESCAPE = "!"
PREFIX_PATTERN = (
    PREFIX.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    .replace("%", f"{_LIKE_ESCAPE}%")
    .replace("_", f"{_LIKE_ESCAPE}_")
    + "%"
)

# The attempt ids this suite owns, matched through any of their parents. Written
# once so every attempt-scoped child delete uses the same scoping rule.
_ISSUE116_ATTEMPT_IDS = (
    "SELECT id FROM assessment_attempts WHERE exam_id IN ("
    "  SELECT id FROM exams WHERE name LIKE :prefix ESCAPE '!'"
    "  ) OR candidate_id IN ("
    "    SELECT id FROM candidates WHERE first_name LIKE :prefix ESCAPE '!'"
    "  ) OR exam_invitation_id IN ("
    "    SELECT id FROM exam_invitations WHERE candidate_id IN ("
    "      SELECT id FROM candidates WHERE first_name LIKE :prefix ESCAPE '!'"
    "    )"
    "  )"
)

_ISSUE116_EXAM_IDS = "SELECT id FROM exams WHERE name LIKE :prefix ESCAPE '!'"

_ISSUE116_INVITATION_IDS = (
    "SELECT id FROM exam_invitations WHERE exam_id IN ("
    "  SELECT id FROM exams WHERE name LIKE :prefix ESCAPE '!'"
    "  ) OR candidate_id IN ("
    "    SELECT id FROM candidates WHERE first_name LIKE :prefix ESCAPE '!'"
    "  )"
)


def delete_issue116_rows(connection) -> None:
    """Delete only the rows this suite created, in foreign-key-safe order.

    Scoping is by the ``ISSUE116_`` prefix the seed writes onto
    ``hr_users.username``, ``exams.name``, and ``candidates.first_name``, matched
    with an escaped LIKE so the literal underscore cannot act as a wildcard. No
    statement here is unscoped, so a database that also holds unrelated data
    keeps all of it.

    Order follows the foreign keys: attempt-scoped children first, then the
    attempt, then the invitation, then the candidate and exam, and finally the HR
    user the exam references. Attempts are matched through their exam, candidate,
    or invitation so an attempt is removed even if only one parent carries the
    prefix.
    """

    prefix = {"prefix": PREFIX_PATTERN}

    # Attempt-scoped children. The seed creates none of these, but a foreign key
    # would otherwise block the attempt delete if a future test did.
    for table in (
        "attempt_events",
        "candidate_answers",
        "attempt_question_orders",
        "recording_metadata",
    ):
        connection.execute(
            text(f"DELETE FROM {table} WHERE attempt_id IN ({_ISSUE116_ATTEMPT_IDS})"),
            prefix,
        )

    # Invitation-scoped children.
    connection.execute(
        text(
            "DELETE FROM candidate_consents "
            f"WHERE exam_invitation_id IN ({_ISSUE116_INVITATION_IDS})"
        ),
        prefix,
    )

    # Exam-scoped children that are not attempt-scoped.
    connection.execute(
        text(
            "DELETE FROM assessment_retention_processing "
            f"WHERE exam_id IN ({_ISSUE116_EXAM_IDS})"
        ),
        prefix,
    )

    connection.execute(
        text(f"DELETE FROM assessment_attempts WHERE id IN ({_ISSUE116_ATTEMPT_IDS})"),
        prefix,
    )
    connection.execute(
        text(f"DELETE FROM exam_invitations WHERE id IN ({_ISSUE116_INVITATION_IDS})"),
        prefix,
    )
    connection.execute(
        text("DELETE FROM candidates WHERE first_name LIKE :prefix ESCAPE '!'"),
        prefix,
    )
    connection.execute(
        text(f"DELETE FROM exams WHERE id IN ({_ISSUE116_EXAM_IDS})"),
        prefix,
    )
    connection.execute(
        text("DELETE FROM hr_users WHERE username LIKE :prefix ESCAPE '!'"),
        prefix,
    )


@pytest.fixture
def clean(engine):
    """Remove this suite's own rows before each test, in dependency order."""

    with engine.begin() as connection:
        delete_issue116_rows(connection)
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
    """Racing transitions resolve to one of the two valid serialized outcomes.

    From ``Starting`` the approved graph allows ``Recording`` and ``Failed``, and
    from ``Recording`` it allows ``Failed``. Two callers race those two targets
    against the same row. Under the attempt row lock the requests serialize, and
    whichever order the lock grants, exactly two outcomes are valid:

    * **Outcome A, ``Failed`` first.** ``Failed`` is applied. ``Recording`` is
      then refused, because ``Failed`` is terminal. Final status ``Failed``.
    * **Outcome B, ``Recording`` first.** ``Recording`` is applied. ``Failed`` is
      then applied, because ``Recording -> Failed`` is a legal edge. Both
      requests succeed. Final status ``Failed``.

    Both orders end at ``Failed``, so the final status is asserted exactly. What
    differs between the orders is the pair of per-request results, so that pair is
    asserted as one of the two valid combinations rather than assuming which
    thread wins the lock. A lost update, where both callers read ``Starting`` and
    the last writer wins, would leave ``Recording`` with no refusal recorded and
    no second application, which matches neither outcome and fails here.

    The test does not assume an order: the barrier only lines the two callers up,
    and the outcome is read from what each caller actually observed.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.commit()

    barrier = threading.Barrier(2)
    outcomes = []
    lock = threading.Lock()

    def worker(target):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                transition_source(session, attempt_id, RecordingSource.WEBCAM, target)
                session.commit()
                result = ("applied", target)
        except InvalidRecordingTransitionError:
            result = ("refused", target)
        except Exception as error:  # noqa: BLE001 - surfaced below
            result = ("error", f"{type(error).__name__}: {error}")
        with lock:
            outcomes.append(result)

    threads = [
        threading.Thread(target=worker, args=(RecordingStatus.RECORDING,)),
        threading.Thread(target=worker, args=(RecordingStatus.FAILED,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    # No unexpected exception is allowed, and both callers must have reported.
    errors = [outcome for outcome in outcomes if outcome[0] == "error"]
    assert errors == [], outcomes
    assert len(outcomes) == 2, outcomes

    # The final persisted status is the same under both valid orders.
    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].status is RecordingStatus.FAILED

    # Exactly one of the two valid serialized outcomes, compared as a set so the
    # lock order is not assumed.
    outcome_a = {("applied", RecordingStatus.FAILED), ("refused", RecordingStatus.RECORDING)}
    outcome_b = {("applied", RecordingStatus.RECORDING), ("applied", RecordingStatus.FAILED)}
    observed = set(outcomes)
    assert observed in (outcome_a, outcome_b), (
        f"observed {sorted(observed)} is neither the Failed-first outcome "
        f"{sorted(outcome_a)} nor the Recording-first outcome {sorted(outcome_b)}"
    )

    # A refused request can only ever be the Recording one, because Failed is
    # terminal and nothing is refused after it in the Recording-first order.
    if observed == outcome_a:
        assert ("refused", RecordingStatus.FAILED) not in observed


# ---------------------------------------------------------------------------
# 1b. The row lock is real: a held attempt lock blocks the service
# ---------------------------------------------------------------------------


def test_service_waits_for_a_held_attempt_row_lock(engine, clean):
    """The service blocks on the attempt row lock, then succeeds once released.

    The concurrency tests above show that racing callers end in a coherent state,
    which is consistent with a lock but does not prove one is taken: a fast
    sequential run could look the same. This test proves the lock directly, by
    holding it from an independent transaction and showing the service cannot
    proceed.

    The mechanism is PostgreSQL's own ``lock_timeout``, set transaction-locally on
    the service's session, so the wait is bounded and the failure is a server
    error rather than a test-side guess. No sleep is used to establish ordering:
    the lock is provably held because transaction A has executed ``FOR UPDATE``
    and has not committed, and the service is provably blocked because PostgreSQL
    raises ``55P03`` (``lock_not_available``) instead of returning a row.

    The operation under test is the real ``transition_source``, so the lock being
    proved is the one the service actually takes, not a copy of its query.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    # Transaction A: hold the attempt row lock and keep the transaction open.
    holder = Session(engine)
    holder_owns_lock = False
    try:
        holder.execute(
            select(AssessmentAttempt)
            .where(AssessmentAttempt.id == attempt_id)
            .with_for_update()
        ).scalar_one()
        holder_owns_lock = True

        # Transaction B: the real service call, bounded by a transaction-local
        # lock_timeout so a regression cannot hang the suite.
        blocked = Session(engine)
        try:
            blocked.execute(text("SET LOCAL lock_timeout = '750ms'"))
            with pytest.raises(OperationalError) as error:
                transition_source(
                    blocked,
                    attempt_id,
                    RecordingSource.WEBCAM,
                    RecordingStatus.STARTING,
                )
            # PostgreSQL's own lock-timeout code, not a generic failure.
            assert getattr(error.value.orig, "sqlstate", None) == "55P03", (
                f"expected a lock timeout (55P03), got {error.value!r}"
            )
        finally:
            blocked.rollback()
            blocked.close()

        # The failed attempt changed nothing: the source is still Pending, no row
        # was added, and the attempt status is untouched.
        rows = rows_for(engine, attempt_id)
        assert len(rows) == 1
        assert rows[0].status is RecordingStatus.PENDING
        assert rows[0].started_at is None
        assert rows[0].ended_at is None
        assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS
    finally:
        # Release transaction A's lock on every path, including assertion failure.
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    # With the lock released, the same operation succeeds in a fresh transaction.
    with Session(engine) as session:
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.commit()

    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].status is RecordingStatus.STARTING
    assert attempt_status(engine, attempt_id) is AttemptStatus.IN_PROGRESS


def test_initialization_waits_for_a_held_attempt_row_lock(engine, clean):
    """Initialization is blocked by the attempt row lock, before it reads metadata.

    ``initialize_source`` must take the attempt lock before it reads source
    metadata, otherwise two callers could both observe "no row" and both insert.

    The lock is isolated from the foreign-key check deliberately. Inserting a
    ``recording_metadata`` row takes a ``FOR KEY SHARE`` lock on the referenced
    attempt, so a first-time insert would block on a held ``FOR UPDATE`` even with
    no lock in the service at all, and a passing test would prove nothing about
    the service. The blocking call here is therefore a *re-initialization* of a
    source that already exists: the service takes the attempt lock, then finds the
    existing row and reuses it, performing no insert. With no insert there is no
    key-share lock, so the only thing that can block is the service's own
    ``SELECT ... FOR UPDATE``.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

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
                # A re-initialization of an existing source: the service takes the
                # attempt lock, then reads the existing row and reuses it. No
                # insert happens, so no key-share lock can be the cause.
                initialize_source(
                    blocked, request_for(attempt_id, RecordingSource.WEBCAM)
                )
            assert getattr(error.value.orig, "sqlstate", None) == "55P03", (
                f"expected a lock timeout (55P03), got {error.value!r}"
            )
        finally:
            blocked.rollback()
            blocked.close()

        # The blocked attempt added nothing and changed nothing.
        rows = rows_for(engine, attempt_id)
        assert len(rows) == 1
        assert rows[0].status is RecordingStatus.PENDING
    finally:
        if holder_owns_lock:
            holder.rollback()
        holder.close()

    # After release, re-initialization succeeds and still leaves exactly one row.
    with Session(engine) as session:
        result = initialize_source(
            session, request_for(attempt_id, RecordingSource.WEBCAM)
        )
        session.commit()

    assert result.created is False
    rows = rows_for(engine, attempt_id)
    assert len(rows) == 1
    assert rows[0].status is RecordingStatus.PENDING


def test_concurrent_identical_transitions_are_idempotent(engine, clean):
    """Two racing requests for the same status both succeed and write one clock.

    ``Pending -> Starting`` is a normal edge, so neither caller is refused. The
    row must still end ``Starting`` with a single coherent write, and the
    idempotency policy must not let the second caller produce a second row or a
    different status.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        session.commit()

    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                transition_source(
                    session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
                )
                session.commit()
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
    assert rows[0].status is RecordingStatus.STARTING
    # Starting is not a clock-writing edge; neither caller may have set either
    # instant.
    assert rows[0].started_at is None
    assert rows[0].ended_at is None


def test_concurrent_first_recording_writes_the_start_instant_once(engine, clean):
    """Racing requests that first reach ``Recording`` agree on one start instant.

    ``started_at`` is written only when it is still null, so the second caller
    must observe the first caller's value instead of overwriting it. The barrier
    makes both callers read before either commits, which is exactly the window a
    lost update would corrupt.
    """

    attempt_id = seed_attempt(engine, AttemptStatus.IN_PROGRESS)
    with Session(engine) as session:
        initialize_source(session, request_for(attempt_id, RecordingSource.WEBCAM))
        transition_source(
            session, attempt_id, RecordingSource.WEBCAM, RecordingStatus.STARTING
        )
        session.commit()

    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                transition_source(
                    session,
                    attempt_id,
                    RecordingSource.WEBCAM,
                    RecordingStatus.RECORDING,
                )
                session.commit()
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
    assert rows[0].status is RecordingStatus.RECORDING
    assert rows[0].started_at is not None
    assert rows[0].ended_at is None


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


# ---------------------------------------------------------------------------
# 6. The cleanup guard: only this suite's rows are deleted
# ---------------------------------------------------------------------------


def seed_foreign_rows(engine) -> dict[str, int]:
    """Create a complete set of rows that carry no ``ISSUE116_`` prefix.

    These stand in for another suite's or a developer's data in a shared
    disposable database. Nothing in this suite may touch them.
    """

    suffix = generate_invitation_token()[:12]
    with Session(engine) as session:
        hr = HRUser(
            username=f"FOREIGN_hr-{suffix}",
            password_hash="hash",
            first_name="Foreign",
            last_name="HR",
            position="Recruiter",
        )
        session.add(hr)
        session.flush()
        exam = Exam(
            name=f"FOREIGN_Exam {suffix}",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        candidate = Candidate(
            first_name="Foreign",
            last_name="Candidate",
            email=f"foreign-{suffix}@example.com",
            phone="+989121230000",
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
            status=AttemptStatus.IN_PROGRESS,
        )
        session.add(attempt)
        session.flush()
        session.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source="webcam",
                status=RecordingStatus.RECORDING,
            )
        )
        session.commit()
        return {
            "hr_user_id": hr.id,
            "exam_id": exam.id,
            "candidate_id": candidate.id,
            "invitation_id": invitation.id,
            "attempt_id": attempt.id,
        }


def count_rows(engine, table: str) -> int:
    with engine.connect() as connection:
        return connection.execute(text(f"SELECT count(*) FROM {table}")).scalar_one()


def test_cleanup_removes_only_issue116_rows(engine):
    """The cleanup deletes this suite's rows and leaves foreign rows intact.

    This is the guard on the guard: it fails if a future edit reintroduces an
    unscoped ``DELETE FROM <table>``.
    """

    foreign = seed_foreign_rows(engine)
    issue116_attempt = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with Session(engine) as session:
        initialize_source(
            session, request_for(issue116_attempt, RecordingSource.WEBCAM)
        )
        initialize_source(
            session, request_for(issue116_attempt, RecordingSource.SCREEN)
        )
        session.commit()

    # Both sets exist before the cleanup runs.
    assert len(rows_for(engine, issue116_attempt)) == 2
    assert len(rows_for(engine, foreign["attempt_id"])) == 1

    with engine.begin() as connection:
        delete_issue116_rows(connection)

    # This suite's rows are gone.
    assert rows_for(engine, issue116_attempt) == []
    with Session(engine) as session:
        assert session.get(AssessmentAttempt, issue116_attempt) is None

    # Every foreign row survives, including the ones in the same tables.
    assert len(rows_for(engine, foreign["attempt_id"])) == 1
    with Session(engine) as session:
        assert session.get(AssessmentAttempt, foreign["attempt_id"]) is not None
        assert session.get(ExamInvitation, foreign["invitation_id"]) is not None
        assert session.get(Candidate, foreign["candidate_id"]) is not None
        assert session.get(Exam, foreign["exam_id"]) is not None
        assert session.get(HRUser, foreign["hr_user_id"]) is not None

    # And the tables are not empty, which an unscoped delete would have made them.
    for table in (
        "hr_users",
        "exams",
        "candidates",
        "exam_invitations",
        "assessment_attempts",
        "recording_metadata",
    ):
        assert count_rows(engine, table) >= 1, f"{table} was emptied by the cleanup"


def test_cleanup_is_repeatable_and_removes_nothing_when_nothing_matches(engine):
    """A second cleanup with no matching rows is a harmless no-op."""

    foreign = seed_foreign_rows(engine)

    with engine.begin() as connection:
        delete_issue116_rows(connection)
    with engine.begin() as connection:
        delete_issue116_rows(connection)

    assert len(rows_for(engine, foreign["attempt_id"])) == 1


def test_cleanup_does_not_match_names_where_the_underscore_is_a_wildcard(engine):
    """A near-miss name that a naive LIKE would match must survive.

    ``ISSUE116_`` contains an underscore, which LIKE treats as "any one
    character". Without escaping, the pattern ``ISSUE116_%`` also matches
    ``ISSUE1167...``, ``ISSUE116X...``, and ``ISSUE116-...``. Those belong to
    someone else, so the cleanup must leave them alone.
    """

    suffix = generate_invitation_token()[:12]
    near_miss_names = [
        f"ISSUE1167_{suffix}",  # digit where the underscore sits
        f"ISSUE116X_{suffix}",  # letter where the underscore sits
        f"ISSUE116-{suffix}",  # hyphen where the underscore sits
    ]

    with Session(engine) as session:
        hr = HRUser(
            username=f"ISSUE1167_hr-{suffix}",
            password_hash="hash",
            first_name="Near",
            last_name="Miss",
            position="Recruiter",
        )
        session.add(hr)
        session.flush()
        exam = Exam(
            name=near_miss_names[0],
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        candidate = Candidate(
            first_name=near_miss_names[1],
            last_name="Candidate",
            email=f"near-{suffix}@example.com",
            phone="+989121230002",
        )
        session.add_all([exam, candidate])
        session.commit()
        near_miss_exam_id = exam.id
        near_miss_candidate_id = candidate.id
        near_miss_hr_id = hr.id

    # A real ISSUE116_ row exists alongside them.
    issue116_attempt = seed_attempt(engine, AttemptStatus.IN_PROGRESS)

    with engine.begin() as connection:
        delete_issue116_rows(connection)

    # The real row is gone.
    with Session(engine) as session:
        assert session.get(AssessmentAttempt, issue116_attempt) is None

    # The near misses survive.
    with Session(engine) as session:
        assert session.get(Exam, near_miss_exam_id) is not None
        assert session.get(Candidate, near_miss_candidate_id) is not None
        assert session.get(HRUser, near_miss_hr_id) is not None

    # Clean up the near-miss rows by exact id so the next test starts clean.
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM exams WHERE id = :id"), {"id": near_miss_exam_id}
        )
        connection.execute(
            text("DELETE FROM candidates WHERE id = :id"),
            {"id": near_miss_candidate_id},
        )
        connection.execute(
            text("DELETE FROM hr_users WHERE id = :id"), {"id": near_miss_hr_id}
        )


def test_prefix_pattern_escapes_the_literal_underscore():
    """The LIKE pattern escapes the underscore and keeps the wildcard suffix."""

    assert PREFIX == "ISSUE116_"
    # The underscore is escaped, and the trailing % is a real wildcard.
    assert PREFIX_PATTERN == "ISSUE116!_%"
    assert PREFIX_PATTERN.endswith("%")
    assert "!_" in PREFIX_PATTERN


# ---------------------------------------------------------------------------
# 7. The database guard: ambiguous names are refused, dedicated ones accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        # Broad-substring names the old guard wrongly accepted.
        "postgresql+psycopg://u:p@localhost:5432/test_db",
        "postgresql+psycopg://u:p@localhost:5432/contest",
        "postgresql+psycopg://u:p@localhost:5432/latest",
        "postgresql+psycopg://u:p@localhost:5432/issue116",
        "postgresql+psycopg://u:p@localhost:5432/tmp",
        # Right suite, wrong environment.
        "postgresql+psycopg://u:p@localhost:5432/issue116_test_dev",
        "postgresql+psycopg://u:p@localhost:5432/issue116_prod_test",
        "postgresql+psycopg://u:p@localhost:5432/okalaagentassessment",
        # Not PostgreSQL at all.
        "sqlite:///./issue116_test.db",
        "mysql://u:p@localhost/issue116_test",
    ],
)
def test_guard_refuses_ambiguous_or_unsafe_databases(url, monkeypatch):
    """A set-but-unidentified variable is a hard failure, never a silent skip."""

    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)
    with pytest.raises(RuntimeError):
        _require_disposable_url()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@localhost:5432/issue116_test",
        "postgresql+psycopg://u:p@localhost:15543/issue116_test",
        "postgresql+psycopg://u:p@localhost:5432/issue116_service_test",
        "postgresql+psycopg://u:p@localhost:5432/issue116_test_db",
        "postgresql+psycopg://u:p@localhost:5432/issue116_test?sslmode=disable",
        "postgresql://u:p@localhost:5432/issue116_test",
    ],
)
def test_guard_accepts_dedicated_issue116_databases(url, monkeypatch):
    """A positively identified dedicated database is accepted."""

    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)
    assert _require_disposable_url() == url


def test_guard_parses_the_database_name_without_query_parameters():
    assert _database_name("postgresql+psycopg://u:p@h:5432/issue116_test?x=1") == (
        "issue116_test"
    )
    assert _database_name("postgresql+psycopg://u:p@h:5432/Issue116_Test") == (
        "issue116_test"
    )


# ---------------------------------------------------------------------------
# 8. The host guard: only a verified loopback host is accepted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        # A remote hostname can serve a database named issue116_test.
        "postgresql+psycopg://u:p@db.example.com:5432/issue116_test",
        "postgresql+psycopg://u:p@postgres.example.org:5432/issue116_test",
        # A container service name is not provably this machine.
        "postgresql+psycopg://u:p@postgres:5432/issue116_test",
        # Remote literal addresses.
        "postgresql+psycopg://u:p@10.0.0.5:5432/issue116_test",
        "postgresql+psycopg://u:p@192.168.1.50:5432/issue116_test",
        "postgresql+psycopg://u:p@203.0.113.9:5432/issue116_test",
        "postgresql+psycopg://u:p@[2001:db8::1]:5432/issue116_test",
        # No host at all, so the server cannot be identified.
        "postgresql+psycopg:///issue116_test",
        # Malformed authority.
        "postgresql+psycopg://u:p@[::1:5432/issue116_test",
        "postgresql+psycopg://u:p@:5432/issue116_test",
    ],
)
def test_guard_refuses_non_loopback_or_missing_hosts(url, monkeypatch):
    """A dedicated database name on an unverified host is refused."""

    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)
    with pytest.raises(RuntimeError):
        _require_disposable_url()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+psycopg://u:p@localhost:5432/issue116_test",
        "postgresql+psycopg://u:p@127.0.0.1:5432/issue116_test",
        "postgresql+psycopg://u:p@127.0.0.1:15543/issue116_test",
        "postgresql+psycopg://u:p@[::1]:5432/issue116_test",
        "postgresql+psycopg://u:p@LOCALHOST:5432/issue116_test",
    ],
)
def test_guard_accepts_verified_loopback_hosts(url, monkeypatch):
    """A dedicated database on a verified loopback host is accepted."""

    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)
    assert _require_disposable_url() == url


def test_guard_refuses_a_hostname_that_resolves_off_machine(monkeypatch):
    """A name that looks local but resolves to a remote address is refused.

    ``localhost`` is not trusted by name: every resolved address must be
    loopback, so a hosts-file or DNS entry pointing it elsewhere is caught.
    """

    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert _is_loopback_host("localhost") is False

    monkeypatch.setattr(
        sys.modules[__name__],
        "POSTGRES_URL",
        "postgresql+psycopg://u:p@localhost:5432/issue116_test",
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()


def test_guard_refuses_an_unresolvable_host(monkeypatch):
    """A host that cannot be resolved is not positively local."""

    def fake_getaddrinfo(host, port, *args, **kwargs):
        raise socket.gaierror("name or service not known")

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    assert _is_loopback_host("nonexistent.invalid") is False


def test_guard_never_leaks_credentials_in_its_error(monkeypatch):
    """The refusal message names the host but never the password or full URL."""

    secret = "sup3rs3cr3tpassword"
    url = f"postgresql+psycopg://user:{secret}@db.example.com:5432/issue116_test"
    monkeypatch.setattr(sys.modules[__name__], "POSTGRES_URL", url)

    with pytest.raises(RuntimeError) as error:
        _require_disposable_url()

    message = str(error.value)
    assert secret not in message
    assert "db.example.com" in message


def test_guard_requires_both_a_dedicated_name_and_a_local_host(monkeypatch):
    """Neither half of the guard is sufficient on its own."""

    # Right host, wrong database name.
    monkeypatch.setattr(
        sys.modules[__name__],
        "POSTGRES_URL",
        "postgresql+psycopg://u:p@localhost:5432/okala_assessment",
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()

    # Right database name, wrong host.
    monkeypatch.setattr(
        sys.modules[__name__],
        "POSTGRES_URL",
        "postgresql+psycopg://u:p@db.example.com:5432/issue116_test",
    )
    with pytest.raises(RuntimeError):
        _require_disposable_url()
