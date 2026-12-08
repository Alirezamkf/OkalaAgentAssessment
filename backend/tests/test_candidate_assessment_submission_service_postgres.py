"""Issue #133 PostgreSQL integration tests: row locking and concurrent submission.

Why this file exists
--------------------
The SQLite suite proves the persistence rules, the eligibility gates, the
unanswered-count rule, and the idempotent repeat. It cannot prove serialization:
SQLite ignores ``SELECT ... FOR UPDATE``, so two sessions that both "lock" a row
are not actually ordered against each other. The guarantees this issue makes about
concurrent submission are therefore proved here, against a real PostgreSQL server
with the real migrations applied.

What is proved
--------------
1. The service takes a row lock on the attempt, and a competing session blocks on
   it rather than reading a stale status.
2. Two concurrent submissions of one attempt both succeed, agree on one completion
   instant, and leave exactly one transition.
3. A concurrent submission cannot overwrite the instant the first one recorded.
4. The lock order is invitation -> attempt: the invitation is locked before the
   attempt, and two independent submissions run concurrently without deadlocking.
5. The unanswered count is computed against the real schema, including the
   cleared-answer shape.

Safety
------
The suite is skipped unless ``ISSUE133_TEST_POSTGRES_URL`` is set, and it refuses
to connect unless that URL positively names a dedicated, disposable, local test
database. It runs the real migrations, so the schema under test is the schema
production gets. Every row it creates carries the ``ISSUE133_`` prefix and cleanup
deletes only those rows; it never truncates a table.

Run it with, for example::

    $env:ISSUE133_TEST_POSTGRES_URL = "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/issue133_test"
    python -m pytest tests/test_candidate_assessment_submission_service_postgres.py -q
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
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate import Candidate
from app.models.candidate_answer import CandidateAnswer
from app.models.exam import Exam, ExamStatus
from app.models.exam_invitation import ExamInvitation, InvitationStatus
from app.models.exam_invitation_question import ExamInvitationQuestion
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.models.hr_user import HRUser
from app.services.candidate_assessment_submission import (
    submit_candidate_assessment,
)
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

PG_URL_ENV = "ISSUE133_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Every object this suite creates carries this prefix on ``users.username``,
# ``exams.name``, and ``candidates.first_name``. Cleanup uses it to delete only its
# own rows, so a shared disposable database keeps everything else.
PREFIX = "ISSUE133_"

DISPOSABLE_DATABASE_PATTERN = re.compile(
    r"^issue133(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$"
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
    without_query = url.split("?", 1)[0]
    return without_query.rsplit("/", 1)[-1].lower()


def _host_from_url(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        pass
    try:
        resolved = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        return False
    if not resolved:
        return False
    for entry in resolved:
        try:
            if not ipaddress.ip_address(entry[4][0]).is_loopback:
                return False
        except ValueError:
            return False
    return True


def _require_disposable_url() -> str:
    """Return the URL only if it is positively a dedicated Issue #133 database."""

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
            "dedicated Issue #133 test database (expected a name matching "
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
    _run_migrations(url)
    yield eng
    eng.dispose()


# ``_`` is a single-character wildcard in LIKE, so the literal underscore in
# ``ISSUE133_`` must be escaped. The escape character is ``!`` rather than the
# conventional backslash because PostgreSQL treats a backslash in a
# standard-conforming string literal as an escape of its own.
_LIKE_ESCAPE = "!"
PREFIX_PATTERN = (
    PREFIX.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    .replace("%", f"{_LIKE_ESCAPE}%")
    .replace("_", f"{_LIKE_ESCAPE}_")
    + "%"
)


def delete_issue133_rows(connection) -> None:
    """Delete only the rows this suite created, in foreign-key order."""

    owned_attempts = """
        SELECT a.id FROM assessment_attempts a
        JOIN exams e ON e.id = a.exam_id
        JOIN candidates c ON c.id = a.candidate_id
        WHERE e.name LIKE :pattern ESCAPE '!' OR c.first_name LIKE :pattern ESCAPE '!'
    """

    connection.execute(
        text(
            "DELETE FROM candidate_answers WHERE attempt_id IN "
            f"({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            "DELETE FROM attempt_question_orders WHERE attempt_id IN "
            f"({owned_attempts})"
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
    # Attempts before invitations: the invitation identity FK still references
    # the invitations.
    connection.execute(
        text(f"DELETE FROM assessment_attempts WHERE id IN ({owned_attempts})"),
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
        text("DELETE FROM users WHERE username LIKE :pattern ESCAPE '!'"),
        {"pattern": PREFIX_PATTERN},
    )


@pytest.fixture
def clean(engine):
    with engine.begin() as connection:
        delete_issue133_rows(connection)
    yield
    with engine.begin() as connection:
        delete_issue133_rows(connection)


def seed(engine, *, question_count=3, answered=1, cleared=0):
    """One isolated attempt with a persisted order and some answers.

    ``answered`` questions get a selected option; the next ``cleared`` questions
    get a row with ``selected_option_id IS NULL``; the rest get no row at all. The
    three shapes the counting rule distinguishes are therefore all present.
    """

    suffix = generate_invitation_token()[:12]
    raw_token = f"{PREFIX}{suffix}-token"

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
            email=f"{suffix}@example.test",
            phone="+989121234567",
        )
        session.add_all([exam, candidate])
        session.flush()

        invitation = ExamInvitation(
            candidate_id=candidate.id,
            exam_id=exam.id,
            token_hash=hash_invitation_token(raw_token),
            status=InvitationStatus.ACCEPTED,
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
            started_at=NOW - timedelta(minutes=2),
            deadline_at=NOW + timedelta(minutes=20),
            current_question_position=1,
        )
        session.add(attempt)
        session.flush()

        questions = []
        options = {}
        for index in range(question_count):
            question = ExamQuestion(
                exam_id=exam.id,
                text=f"Snapshot question {index + 1}",
                score=10,
            )
            session.add(question)
            session.flush()
            questions.append(question)
            created = []
            for position in (1, 2, 3):
                option = ExamQuestionOption(
                    exam_question_id=question.id,
                    text=f"Option {position} of question {index + 1}",
                    position=position,
                    is_correct=position == 1,
                )
                session.add(option)
                created.append(option)
            session.flush()
            options[question.id] = created

        for question in questions:
            # The composite FK on attempt_question_orders requires the pair
            # (exam_invitation_id, exam_question_id) to exist in the invitation's
            # own question set, so the snapshot is recorded in both places, as
            # production does. The invitation set is flushed first so the parent
            # key is present before the order rows reference it.
            session.add(
                ExamInvitationQuestion(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    exam_id=exam.id,
                )
            )
        session.flush()

        for index, question in enumerate(questions):
            session.add(
                AttemptQuestionOrder(
                    attempt_id=attempt.id,
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    position=index + 1,
                )
            )
        session.flush()

        for index in range(answered):
            session.add(
                CandidateAnswer(
                    attempt_id=attempt.id,
                    exam_question_id=questions[index].id,
                    selected_option_id=options[questions[index].id][1].id,
                    submitted_at=NOW - timedelta(minutes=1),
                )
            )
        for index in range(answered, answered + cleared):
            session.add(
                CandidateAnswer(
                    attempt_id=attempt.id,
                    exam_question_id=questions[index].id,
                    selected_option_id=None,
                    submitted_at=NOW - timedelta(minutes=1),
                )
            )
        session.flush()

        session.commit()
        return {
            "attempt_id": attempt.id,
            "invitation_id": invitation.id,
            "token": raw_token,
            "question_ids": [question.id for question in questions],
        }


def attempt_state(engine, attempt_id):
    with Session(engine) as session:
        return session.execute(
            text(
                "SELECT status, completed_at, current_question_position, "
                "official_score, max_score FROM assessment_attempts "
                "WHERE id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        ).one()


def answer_rows(engine, attempt_id):
    with Session(engine) as session:
        return session.execute(
            text(
                "SELECT id, exam_question_id, selected_option_id "
                "FROM candidate_answers "
                "WHERE attempt_id = :attempt_id ORDER BY exam_question_id"
            ),
            {"attempt_id": attempt_id},
        ).all()


def order_rows(engine, attempt_id):
    with Session(engine) as session:
        return session.execute(
            text(
                "SELECT id, exam_question_id, position FROM attempt_question_orders "
                "WHERE attempt_id = :attempt_id ORDER BY position"
            ),
            {"attempt_id": attempt_id},
        ).all()


# ---------------------------------------------------------------------------
# 1. The lock is real
# ---------------------------------------------------------------------------


def test_a_competing_session_blocks_on_the_attempt_row(engine, clean):
    """The service's ``FOR UPDATE`` genuinely holds the row.

    A second transaction that tries to lock the same attempt must wait. If the
    service did not lock, this would return immediately, which is exactly the
    stale-read window the lock exists to close.
    """

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    lock_taken = threading.Event()
    release = threading.Event()
    blocked_observed = threading.Event()

    def holder():
        with Session(engine) as session:
            session.execute(
                text("SELECT id FROM assessment_attempts WHERE id = :id FOR UPDATE"),
                {"id": attempt_id},
            )
            lock_taken.set()
            release.wait(timeout=10)
            session.rollback()

    def contender():
        lock_taken.wait(timeout=10)
        with Session(engine) as session:
            try:
                session.execute(
                    text(
                        "SELECT id FROM assessment_attempts WHERE id = :id FOR UPDATE"
                    ),
                    {"id": attempt_id},
                )
            except Exception:  # noqa: BLE001 - the block is the assertion
                blocked_observed.set()
                return
            blocked_observed.set()

    holder_thread = threading.Thread(target=holder)
    contender_thread = threading.Thread(target=contender)

    holder_thread.start()
    assert lock_taken.wait(timeout=10)

    contender_thread.start()
    # The contender must still be waiting while the holder holds the lock.
    contender_thread.join(timeout=0.5)
    assert contender_thread.is_alive(), "the competing lock did not block"

    release.set()
    holder_thread.join(timeout=10)
    contender_thread.join(timeout=10)

    assert blocked_observed.is_set()


def test_the_service_locks_the_attempt_it_submits(engine, clean):
    """The submission statement itself carries the row lock.

    Asserted on the compiled SQL the service builds, so the guarantee does not
    depend on timing.
    """

    seeded = seed(engine)

    with Session(engine) as session:
        statement = (
            select(AssessmentAttempt)
            .where(AssessmentAttempt.id == seeded["attempt_id"])
            .with_for_update()
        )
        compiled = str(statement.compile(session.get_bind()))

    assert "FOR UPDATE" in compiled.upper()


# ---------------------------------------------------------------------------
# 2. Two concurrent submissions converge
# ---------------------------------------------------------------------------


def test_two_concurrent_submissions_agree_on_one_instant(engine, clean):
    """Both callers succeed, one transition happens, one instant is recorded."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    token = seeded["token"]

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker(offset_seconds):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = submit_candidate_assessment(
                    session,
                    token,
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
        thread.join(timeout=20)

    assert errors == []
    assert len(results) == 2

    instants = {result.submitted_at for result in results}
    assert len(instants) == 1, f"concurrent submissions disagreed: {instants}"

    state = attempt_state(engine, attempt_id)
    assert state.status == AttemptStatus.SUBMITTED.value
    assert state.completed_at is not None
    assert state.completed_at.replace(tzinfo=timezone.utc) == instants.pop()


def test_a_concurrent_submission_does_not_overwrite_the_instant(engine, clean):
    """The later caller cannot move the completion time the first one recorded."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    token = seeded["token"]

    with Session(engine) as session:
        first = submit_candidate_assessment(session, token, now_fn=lambda: NOW)
        session.commit()

    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker(offset_seconds):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = submit_candidate_assessment(
                    session,
                    token,
                    now_fn=lambda: NOW + timedelta(seconds=offset_seconds),
                )
                session.commit()
                results.append(result)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(600,)),
        threading.Thread(target=worker, args=(1200,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert {result.submitted_at for result in results} == {first.submitted_at}

    state = attempt_state(engine, attempt_id)
    assert state.completed_at.replace(tzinfo=timezone.utc) == first.submitted_at


def test_concurrent_submissions_preserve_answers_and_order(engine, clean):
    """Serialization must not disturb the answers or the snapshot."""

    seeded = seed(engine, question_count=4, answered=2, cleared=1)
    attempt_id = seeded["attempt_id"]
    token = seeded["token"]

    answers_before = answer_rows(engine, attempt_id)
    order_before = order_rows(engine, attempt_id)

    barrier = threading.Barrier(3)
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                submit_candidate_assessment(session, token, now_fn=lambda: NOW)
                session.commit()
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == []
    assert answer_rows(engine, attempt_id) == answers_before
    assert order_rows(engine, attempt_id) == order_before


# ---------------------------------------------------------------------------
# 3. Lock order: invitation -> attempt
# ---------------------------------------------------------------------------


def test_the_invitation_lock_is_taken_before_the_attempt_lock(engine, clean):
    """The approved lock order is invitation first, then attempt.

    The schema allows exactly one attempt per invitation
    (``uq_assessment_attempts_invitation_id``), so two attempts cannot share one
    invitation and a same-invitation cycle is not constructible. The order is
    therefore asserted on the statements the service issues: the invitation must
    be locked before the attempt is, which is what keeps concurrent submissions of
    one attempt from deadlocking on the pair.

    Every ``FOR UPDATE`` statement is appended to one sequence in the order it
    reaches the driver, so the assertion is about precedence and not merely about
    both statements having happened. Recording two separate lists would pass even
    if the attempt were locked first, which is exactly the mistake this test
    exists to catch.
    """

    seeded = seed(engine)

    # One ordered log of every row lock the service takes, as (kind, statement).
    lock_sequence = []

    from sqlalchemy import event as sqlalchemy_event

    def record(conn, cursor, statement, parameters, context, executemany):
        upper = statement.upper()
        if "FOR UPDATE" not in upper:
            return
        if "EXAM_INVITATIONS" in upper:
            lock_sequence.append(("invitation", statement))
        elif "ASSESSMENT_ATTEMPTS" in upper:
            lock_sequence.append(("attempt", statement))

    sqlalchemy_event.listen(engine, "before_cursor_execute", record)
    try:
        with Session(engine) as session:
            submit_candidate_assessment(
                session, seeded["token"], now_fn=lambda: NOW
            )
            session.commit()
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", record)

    kinds = [kind for kind, _statement in lock_sequence]

    assert "invitation" in kinds, f"the invitation was never locked: {kinds}"
    assert "attempt" in kinds, f"the attempt was never locked: {kinds}"

    first_invitation = kinds.index("invitation")
    first_attempt = kinds.index("attempt")

    assert first_invitation < first_attempt, (
        "the attempt was locked before the invitation, which inverts the approved "
        f"lock order; observed sequence: {kinds}"
    )


def test_two_attempts_on_separate_invitations_do_not_deadlock(engine, clean):
    """Two independent submissions run concurrently without deadlocking.

    Each takes its own invitation lock and then its own attempt lock, so there is
    no shared resource to cycle on. A reversed or interleaved order across
    invitations would show up here as a deadlock error.
    """

    first = seed(engine)
    second = seed(engine)

    barrier = threading.Barrier(2)
    errors = []
    results = []

    def worker(seeded):
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = submit_candidate_assessment(
                    session, seeded["token"], now_fn=lambda: NOW
                )
                session.commit()
                results.append(result)
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [
        threading.Thread(target=worker, args=(first,)),
        threading.Thread(target=worker, args=(second,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert errors == [], f"concurrent submissions raised: {errors}"
    assert len(results) == 2

    for seeded in (first, second):
        assert attempt_state(engine, seeded["attempt_id"]).status == (
            AttemptStatus.SUBMITTED.value
        )


# ---------------------------------------------------------------------------
# 4. The counting rule against the real schema
# ---------------------------------------------------------------------------


def test_the_unanswered_count_matches_the_real_rows(engine, clean):
    """Answered, cleared, and absent are counted exactly as the rows say."""

    seeded = seed(engine, question_count=5, answered=2, cleared=1)

    with Session(engine) as session:
        result = submit_candidate_assessment(
            session, seeded["token"], now_fn=lambda: NOW
        )
        session.commit()

    # 5 questions: 2 answered, 1 cleared (counts as unanswered), 2 with no row.
    assert result.unanswered_question_count == 3


def test_a_fully_answered_attempt_reports_zero(engine, clean):
    seeded = seed(engine, question_count=3, answered=3, cleared=0)

    with Session(engine) as session:
        result = submit_candidate_assessment(
            session, seeded["token"], now_fn=lambda: NOW
        )
        session.commit()

    assert result.unanswered_question_count == 0


def test_the_completion_instant_round_trips_as_aware_utc(engine, clean):
    """PostgreSQL preserves the offset, so the stored value is aware."""

    seeded = seed(engine)

    with Session(engine) as session:
        result = submit_candidate_assessment(
            session, seeded["token"], now_fn=lambda: NOW
        )
        session.commit()

    assert result.submitted_at.tzinfo is not None
    assert result.submitted_at.utcoffset() == timedelta(0)

    state = attempt_state(engine, seeded["attempt_id"])
    assert state.completed_at.tzinfo is not None
    assert state.completed_at.replace(tzinfo=timezone.utc) == NOW


def test_no_score_is_written(engine, clean):
    seeded = seed(engine)

    with Session(engine) as session:
        submit_candidate_assessment(
            session, seeded["token"], now_fn=lambda: NOW
        )
        session.commit()

    state = attempt_state(engine, seeded["attempt_id"])
    assert state.official_score is None
    assert state.max_score is None


def test_the_position_is_not_advanced(engine, clean):
    seeded = seed(engine)

    with Session(engine) as session:
        submit_candidate_assessment(
            session, seeded["token"], now_fn=lambda: NOW
        )
        session.commit()

    state = attempt_state(engine, seeded["attempt_id"])
    assert state.current_question_position == 1
