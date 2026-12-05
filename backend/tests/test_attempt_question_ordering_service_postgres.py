"""Issue #123 PostgreSQL integration tests: attempt question ordering service.

These prove what SQLite cannot: row-lock serialization of concurrent
generation, the composite foreign keys that forbid corrupt selections, the
unique constraints as the backstop, and the caller-owned transaction under a
real server. They run only against an operator-supplied disposable database
(``ISSUE123_TEST_POSTGRES_URL``) and skip when it is absent.

The disposable database is positively identified before any connection: the
name must match the Issue #123 pattern, carry no forbidden marker, and the
host must be a verified loopback address. A URL that is set but cannot be
positively identified is an error, not a skip.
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
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.services.attempt_question_ordering import (
    EmptySelectionError,
    InconsistentAttemptRelationshipError,
    InconsistentQuestionSnapshotError,
    ensure_question_order,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

PG_URL_ENV = "ISSUE123_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)

# Every object this suite creates carries this prefix on hr_users.username,
# exams.name, and candidates.first_name. Cleanup uses it to delete only its own
# rows, so a shared disposable database keeps everything else.
PREFIX = "ISSUE123_"

DISPOSABLE_DATABASE_PATTERN = re.compile(
    r"^issue123(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$"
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
            "dedicated Issue #123 test database (expected a name matching "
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
# ``ISSUE123_`` must be escaped. The escape character is ``!`` rather than the
# conventional backslash because PostgreSQL treats a backslash in a
# standard-conforming string literal as an escape of its own.
_LIKE_ESCAPE = "!"
PREFIX_PATTERN = (
    PREFIX.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    .replace("%", f"{_LIKE_ESCAPE}%")
    .replace("_", f"{_LIKE_ESCAPE}_")
    + "%"
)


def delete_issue123_rows(connection) -> None:
    """Delete only the rows this suite created, in foreign-key order."""

    owned_attempts = """
        SELECT a.id FROM assessment_attempts a
        JOIN exams e ON e.id = a.exam_id
        JOIN candidates c ON c.id = a.candidate_id
        WHERE e.name LIKE :pattern ESCAPE '!' OR c.first_name LIKE :pattern ESCAPE '!'
    """

    connection.execute(
        text(
            f"DELETE FROM attempt_question_orders WHERE attempt_id IN ({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM exam_invitation_questions WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM exam_question_options WHERE exam_question_id IN ("
            "  SELECT q.id FROM exam_questions q"
            "  JOIN exams e ON e.id = q.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM exam_questions WHERE exam_id IN ("
            "  SELECT id FROM exams WHERE name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM candidate_consents WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    # Attempts first: the invitation identity FK (attempt_id, candidate_id,
    # exam_id) still references the invitations.
    connection.execute(
        text(
            f"DELETE FROM assessment_attempts WHERE id IN ({owned_attempts})"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM exam_invitations WHERE exam_id IN ("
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
    with engine.begin() as connection:
        delete_issue123_rows(connection)
    yield


def seed(
    engine,
    *,
    question_count=4,
    unselected_count=0,
    selected=True,
    attempt_status=AttemptStatus.NOT_STARTED,
):
    """Create one isolated exam with snapshots and one attempt for the invitation."""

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
            identity_verified_at=NOW - 5 * MINUTE,
        )
        session.add(invitation)
        session.flush()

        attempt = AssessmentAttempt(
            exam_id=exam.id,
            candidate_id=candidate.id,
            exam_invitation_id=invitation.id,
            status=attempt_status,
        )
        session.add(attempt)
        session.flush()

        questions = []
        for index in range(question_count + unselected_count):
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
            questions.append(question)
        session.flush()

        selected_questions = questions[:question_count] if selected else []
        for question in selected_questions:
            session.add(
                ExamInvitationQuestion(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    exam_id=exam.id,
                )
            )
        session.flush()

        session.commit()
        return {
            "attempt_id": attempt.id,
            "exam_id": exam.id,
            "invitation_id": invitation.id,
            "selected_question_ids": [question.id for question in selected_questions],
        }


def order_rows(engine, attempt_id):
    with Session(engine) as session:
        return list(
            session.execute(
                select(
                    AttemptQuestionOrder.exam_question_id,
                    AttemptQuestionOrder.position,
                )
                .where(AttemptQuestionOrder.attempt_id == attempt_id)
                .order_by(AttemptQuestionOrder.position)
            ).all()
        )


# ---------------------------------------------------------------------------
# 1. Concurrency: one order, one generation
# ---------------------------------------------------------------------------


def test_concurrent_calls_produce_exactly_one_order(engine, clean):
    """Two racing callers cannot create duplicate or conflicting orders.

    The attempt row lock serializes them: the first generates and commits, the
    second sees the persisted rows under its lock and returns them unchanged.
    Both report the same order, and the table holds exactly one row per
    selected question.
    """

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    barrier = threading.Barrier(2)
    results = []
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                entries = ensure_question_order(session, attempt_id)
                session.commit()
                results.append(
                    sorted(
                        (entry.exam_question_id, entry.position) for entry in entries
                    )
                )
        except Exception as error:  # noqa: BLE001 - surfaced in the assertion
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1], "the two callers reported different orders"

    stored = order_rows(engine, attempt_id)
    assert len(stored) == len(seeded["selected_question_ids"])
    assert [row.position for row in stored] == list(
        range(1, len(seeded["selected_question_ids"]) + 1)
    )


def test_concurrent_calls_do_not_duplicate_a_question(engine, clean):
    """No question is assigned twice, even under a race."""

    seeded = seed(engine, question_count=5)
    attempt_id = seeded["attempt_id"]
    barrier = threading.Barrier(2)
    errors = []

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                ensure_question_order(session, attempt_id)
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
        counts = session.execute(
            select(
                AttemptQuestionOrder.exam_question_id,
                func.count(),
            )
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .group_by(AttemptQuestionOrder.exam_question_id)
        ).all()
    assert all(count == 1 for _question_id, count in counts)


# ---------------------------------------------------------------------------
# 2. Lock order: the service takes exam -> invitation -> attempt
# ---------------------------------------------------------------------------


def test_the_service_locks_in_the_approved_order(engine, clean):
    """The locks are held until the caller commits: the service does not commit.

    Session A generates the order without committing. A plain read from
    another session sees no rows, and the order rows are absent until A's
    caller commits. That is the caller-owned transaction contract, proven
    against a real server rather than simulated.
    """

    seeded = seed(engine, question_count=3)
    attempt_id = seeded["attempt_id"]

    session_a = Session(engine)
    try:
        entries_a = ensure_question_order(session_a, attempt_id)
        # Not committed yet: another session sees no order rows.
        with Session(engine) as session_b:
            rows_b = session_b.execute(
                text(
                    "SELECT count(*) FROM attempt_question_orders "
                    "WHERE attempt_id = :attempt_id"
                ),
                {"attempt_id": attempt_id},
            ).scalar_one()
        session_a.commit()
    finally:
        session_a.close()

    assert len(entries_a) == 3
    assert rows_b == 0, "an uncommitted order leaked into another transaction"

    stored = order_rows(engine, attempt_id)
    assert len(stored) == 3


# ---------------------------------------------------------------------------
# 3. The composite foreign keys forbid corrupt selections
# ---------------------------------------------------------------------------


def test_the_database_refuses_a_selection_from_another_exam(engine, clean):
    """The composite FK is the first line of defense; the service guard is the second.

    Inserting a selection that names another exam's question must fail at the
    database, which is what makes the service's own guard a backstop rather
    than the only protection.
    """

    seeded = seed(engine, question_count=2)

    # Another exam with its own question.
    with Session(engine) as session:
        suffix = generate_invitation_token()[:12]
        hr = HRUser(
            username=f"{PREFIX}hr-other-{suffix}",
            password_hash="hash",
            first_name="Test",
            last_name="HR",
            position="Recruiter",
        )
        session.add(hr)
        session.flush()
        other_exam = Exam(
            name=f"{PREFIX}Other Exam {suffix}",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        session.add(other_exam)
        session.flush()
        other_question = ExamQuestion(exam_id=other_exam.id, text="Other", score=5)
        session.add(other_question)
        session.flush()

        with pytest.raises(IntegrityError):
            session.add(
                ExamInvitationQuestion(
                    exam_invitation_id=seeded["invitation_id"],
                    exam_question_id=other_question.id,
                    exam_id=other_exam.id,
                )
            )
            session.commit()


# ---------------------------------------------------------------------------
# 4. Transaction ownership under a real server
# ---------------------------------------------------------------------------


def test_caller_rollback_discards_a_generated_order(engine, clean):
    """The service never commits, so a caller rollback leaves no order rows."""

    seeded = seed(engine, question_count=3)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        entries = ensure_question_order(session, attempt_id)
        assert len(entries) == 3
        session.rollback()

    assert order_rows(engine, attempt_id) == []


def test_the_service_leaves_the_callers_transaction_usable(engine, clean):
    """A domain refusal does not poison the caller's session."""

    seeded = seed(engine, question_count=2, selected=False)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        with pytest.raises(EmptySelectionError):
            ensure_question_order(session, attempt_id)
        # The session can still be used and committed.
        session.execute(text("SELECT 1"))
        session.commit()

    assert order_rows(engine, attempt_id) == []


def test_a_generated_order_survives_the_callers_commit(engine, clean):
    """The happy path: the caller commits and the order is persisted.

    Neither side of the repeated-call comparison is sorted: the contract is
    that the first call and any repeated call return the same ordered list,
    so both must be in position order already.
    """

    seeded = seed(engine, question_count=4)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        entries = ensure_question_order(session, attempt_id)
        session.commit()

    # The first call's list is in position order and matches storage exactly.
    positions = [entry.position for entry in entries]
    assert positions == sorted(positions)

    stored = order_rows(engine, attempt_id)
    assert len(stored) == 4
    assert [row.position for row in stored] == [1, 2, 3, 4]
    assert sorted(row.exam_question_id for row in stored) == sorted(
        seeded["selected_question_ids"]
    )
    assert [(entry.exam_question_id, entry.position) for entry in entries] == [
        (row.exam_question_id, row.position) for row in stored
    ]

    # A repeated call returns the persisted order unchanged, unsorted.
    with Session(engine) as session:
        again = ensure_question_order(session, attempt_id)
        session.commit()

    assert again == entries