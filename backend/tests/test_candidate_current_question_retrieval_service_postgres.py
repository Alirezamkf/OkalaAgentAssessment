"""Issue #124 PostgreSQL integration tests: candidate current question retrieval.

These prove what SQLite cannot: the composite foreign keys that forbid a corrupt
attempt/invitation/exam relationship, that the corruption is refused at the
database before the service's guard is ever reached, and that retrieval is a
true read under a real server, including across separate connections and
committed transactions. They run only against an operator-supplied disposable
database (``ISSUE124_TEST_POSTGRES_URL``) and skip when it is absent.

The disposable database is positively identified before any connection: the
name must match the Issue #124 pattern, carry no forbidden marker, and the host
must be a verified loopback address. A URL that is set but cannot be positively
identified is an error, not a skip. Cleanup deletes only rows carrying this
suite's ``ISSUE124_`` prefix.
"""

import ipaddress
import os
import re
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.schemas.candidate_question import CandidateQuestion
from app.services.attempt_question_ordering import ensure_question_order
from app.services.candidate_current_question_retrieval import (
    AttemptNotInProgressError,
    InconsistentAttemptRelationshipError,
    InconsistentQuestionSnapshotError,
    InvalidPositionError,
    MissingQuestionOrderError,
    get_candidate_current_question,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

PG_URL_ENV = "ISSUE124_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Every object this suite creates carries this prefix on hr_users.username,
# exams.name, and candidates.first_name. Cleanup uses it to delete only its own
# rows, so a shared disposable database keeps everything else.
PREFIX = "ISSUE124_"

DISPOSABLE_DATABASE_PATTERN = re.compile(
    r"^issue124(?:[_-][a-z0-9]+)*[_-]test(?:[_-][a-z0-9]+)*$"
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
            "dedicated Issue #124 test database (expected a name matching "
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
# ``ISSUE124_`` must be escaped. The escape character is ``!`` rather than the
# conventional backslash because PostgreSQL treats a backslash in a
# standard-conforming string literal as an escape of its own.
_LIKE_ESCAPE = "!"
PREFIX_PATTERN = (
    PREFIX.replace(_LIKE_ESCAPE, _LIKE_ESCAPE * 2)
    .replace("%", f"{_LIKE_ESCAPE}%")
    .replace("_", f"{_LIKE_ESCAPE}_")
    + "%"
)


def delete_issue124_rows(connection) -> None:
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
            f"DELETE FROM exam_question_options WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    connection.execute(
        text(
            f"DELETE FROM exam_questions WHERE exam_invitation_id IN ("
            "  SELECT i.id FROM exam_invitations i"
            "  JOIN exams e ON e.id = i.exam_id"
            "  WHERE e.name LIKE :pattern ESCAPE '!'"
            ")"
        ),
        {"pattern": PREFIX_PATTERN},
    )
    # Attempts before invitations: the invitation identity FK
    # (attempt_id, candidate_id, exam_id) still references the invitations.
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
        delete_issue124_rows(connection)
    yield


def seed(
    engine,
    *,
    question_count=4,
    attempt_status=AttemptStatus.IN_PROGRESS,
):
    """One isolated published exam with snapshots and one attempt, order persisted."""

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
            status=attempt_status,
        )
        session.add(attempt)
        session.flush()

        questions = []
        for index in range(question_count):
            question = ExamQuestion(
                exam_invitation_id=invitation.id,
                text=f"Snapshot question {index + 1}",
                score=10 + index,
                image_reference=(
                    f"images/question-{index + 1}.png" if index % 2 == 0 else None
                ),
            )
            session.add(question)
            session.flush()
            for position in (10, 20, 30):
                session.add(
                    ExamQuestionOption(
                        exam_invitation_id=invitation.id,
                        exam_question_id=question.id,
                        text=f"Option {position} of question {index + 1}",
                        position=position,
                        is_correct=position == 10,
                    )
                )
            questions.append(question)
        session.flush()

        # The order is built by the Issue #123 service, so the rows under test
        # are the ones production would produce.
        ensure_question_order(session, attempt.id)

        session.commit()
        return {
            "attempt_id": attempt.id,
            "exam_id": exam.id,
            "invitation_id": invitation.id,
            "candidate_id": candidate.id,
            "question_ids": [question.id for question in questions],
        }


def order_of(engine, attempt_id):
    """The persisted order: question ids in position order."""

    with Session(engine) as session:
        return [
            row.exam_question_id
            for row in session.execute(
                text(
                    "SELECT exam_question_id FROM attempt_question_orders "
                    "WHERE attempt_id = :attempt_id ORDER BY position"
                ),
                {"attempt_id": attempt_id},
            ).all()
        ]


def question_at(engine, attempt_id, position):
    with Session(engine) as session:
        return session.execute(
            text(
                "SELECT exam_question_id FROM attempt_question_orders "
                "WHERE attempt_id = :attempt_id AND position = :position"
            ),
            {"attempt_id": attempt_id, "position": position},
        ).scalar_one_or_none()


def attempt_state(engine, attempt_id):
    with Session(engine) as session:
        row = session.execute(
            text(
                "SELECT status, current_question_position, started_at, completed_at, "
                "deadline_at, official_score, max_score, hr_decision "
                "FROM assessment_attempts WHERE id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        ).one()
        return row


# ---------------------------------------------------------------------------
# 1. Retrieval against the real schema
# ---------------------------------------------------------------------------


def test_retrieval_reads_the_persisted_order(engine, clean):
    """Each position returns the question the persisted order assigns to it."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        for position in (1, 2, 3, 4):
            result = get_candidate_current_question(session, attempt_id, position)
            assert result.id == question_at(engine, attempt_id, position)
            assert result.position == position

    stored = order_of(engine, attempt_id)
    assert len(stored) == 4
    assert sorted(stored) == sorted(seeded["question_ids"])


def test_options_come_back_in_stored_position_order(engine, clean):
    """Options arrive ascending by stored position from the real table."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    target = question_at(engine, attempt_id, 1)

    with Session(engine) as session:
        result = get_candidate_current_question(session, attempt_id, 1)

    with Session(engine) as session:
        stored = session.execute(
            text(
                "SELECT id, text, position FROM exam_question_options "
                "WHERE exam_question_id = :question_id ORDER BY position"
            ),
            {"question_id": target},
        ).all()

    assert [option.position for option in result.options] == [
        row.position for row in stored
    ]
    assert [option.option_text for option in result.options] == [
        row.text for row in stored
    ]
    assert [option.position for option in result.options] == [10, 20, 30]


def test_image_reference_round_trips(engine, clean):
    """The stored image reference is returned verbatim, and ``None`` stays ``None``."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    ordered = order_of(engine, attempt_id)

    with Session(engine) as session:
        rows = session.execute(
            text(
                "SELECT id, image_reference FROM exam_questions "
                "WHERE id = ANY(:ids)"
            ),
            {"ids": seeded["question_ids"]},
        ).all()
    stored_by_id = {row.id: row.image_reference for row in rows}

    with Session(engine) as session:
        for position, question_id in enumerate(ordered, start=1):
            result = get_candidate_current_question(session, attempt_id, position)
            assert result.image_reference == stored_by_id[question_id]

    assert any(value is None for value in stored_by_id.values())
    assert any(value is not None for value in stored_by_id.values())


# ---------------------------------------------------------------------------
# 2. No leakage from the real columns
# ---------------------------------------------------------------------------


def test_the_response_has_no_answer_metadata(engine, clean):
    """No score, correctness flag, or HR metadata is representable in the response."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = get_candidate_current_question(session, attempt_id, 1)

    payload = result.model_dump()
    assert set(payload) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }
    for option in payload["options"]:
        assert set(option) == {"id", "option_text", "position"}

    serialized = repr(payload).lower()
    for forbidden in ("is_correct", "score", "template", "hr_", "password"):
        assert forbidden not in serialized

    # The stored rows really do carry the excluded fields, so the exclusion is
    # the mapping's doing and not the absence of the data.
    target = question_at(engine, attempt_id, 1)
    with Session(engine) as session:
        question_row = session.execute(
            text("SELECT score FROM exam_questions WHERE id = :id"),
            {"id": target},
        ).one()
        correct = session.execute(
            text(
                "SELECT count(*) FROM exam_question_options "
                "WHERE exam_question_id = :id AND is_correct"
            ),
            {"id": target},
        ).scalar_one()

    assert question_row.score > 0
    assert correct == 1


# ---------------------------------------------------------------------------
# 3. Refusals, including ones the database itself prevents
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_non_running_attempt_is_refused(engine, clean, status):
    """Every non-running status refuses retrieval and leaves the row untouched."""

    seeded = seed(engine, attempt_status=status)
    attempt_id = seeded["attempt_id"]
    before = attempt_state(engine, attempt_id)

    with Session(engine) as session:
        with pytest.raises(AttemptNotInProgressError):
            get_candidate_current_question(session, attempt_id, 1)

    assert attempt_state(engine, attempt_id) == before


def test_a_position_with_no_order_row_is_refused(engine, clean):
    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    assert question_at(engine, attempt_id, 99) is None

    with Session(engine) as session:
        with pytest.raises(MissingQuestionOrderError):
            get_candidate_current_question(session, attempt_id, 99)


@pytest.mark.parametrize("position", [0, -1])
def test_a_non_positive_position_is_refused(engine, clean, position):
    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        with pytest.raises(InvalidPositionError):
            get_candidate_current_question(session, attempt_id, position)


def test_the_database_refuses_an_attempt_pointing_at_a_missing_invitation(engine, clean):
    """The composite FK is the first line of defense; the guard is the second.

    Repointing the attempt at an invitation id that does not exist must fail at
    the database. That is what makes the service's relationship check a
    backstop rather than the only protection.
    """

    seeded = seed(engine)

    with Session(engine) as session:
        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE assessment_attempts SET exam_invitation_id = 999999 "
                    "WHERE id = :attempt_id"
                ),
                {"attempt_id": seeded["attempt_id"]},
            )
            session.commit()


def test_the_database_refuses_an_order_row_for_another_invitations_question(engine, clean):
    """An order row cannot name a question outside the attempt's exam."""

    seeded = seed(engine)

    with Session(engine) as session:
        # A second exam with its own snapshot question.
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
        other_invitation = ExamInvitation(
            candidate_id=seeded["candidate_id"],
            exam_id=other_exam.id,
            token_hash=hash_invitation_token(generate_invitation_token()),
            status=InvitationStatus.PENDING,
            created_at=NOW - DAY,
            expires_at=NOW + DAY,
        )
        session.add(other_invitation)
        session.flush()
        other_question = ExamQuestion(
            exam_invitation_id=other_invitation.id,
            text="Other invitation question",
            score=5,
        )
        session.add(other_question)
        session.flush()

        with pytest.raises(IntegrityError):
            session.execute(
                text(
                    "UPDATE attempt_question_orders SET exam_question_id = :question_id "
                    "WHERE attempt_id = :attempt_id AND position = 1"
                ),
                {
                    "question_id": other_question.id,
                    "attempt_id": seeded["attempt_id"],
                },
            )
            session.commit()


# ---------------------------------------------------------------------------
# 4. Read-only under a real server
# ---------------------------------------------------------------------------


def test_retrieval_changes_nothing_on_disk(engine, clean):
    """The attempt row, its events, and the order rows are byte-identical after."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]
    before_state = attempt_state(engine, attempt_id)
    before_order = order_of(engine, attempt_id)

    with Session(engine) as session:
        for position in (1, 2, 3, 4):
            get_candidate_current_question(session, attempt_id, position)
        session.commit()

    assert attempt_state(engine, attempt_id) == before_state
    assert order_of(engine, attempt_id) == before_order

    with Session(engine) as session:
        events = session.execute(
            text(
                "SELECT count(*) FROM attempt_events WHERE attempt_id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        ).scalar_one()
    assert events == 0


def test_retrieval_is_repeatable_across_connections(engine, clean):
    """Separate connections and committed transactions return identical content."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        first = get_candidate_current_question(session, attempt_id, 1)

    with Session(engine) as session:
        second = get_candidate_current_question(session, attempt_id, 1)

    assert first == second
    assert first.model_dump() == second.model_dump()


def test_the_callers_transaction_is_not_consumed(engine, clean):
    """The service leaves the caller's transaction open for the caller to decide."""

    seeded = seed(engine)
    attempt_id = seeded["attempt_id"]

    with Session(engine) as session:
        result = get_candidate_current_question(session, attempt_id, 1)
        assert isinstance(result, CandidateQuestion)
        # The session is still usable, and nothing was committed by the service.
        session.execute(text("SELECT 1"))
        session.commit()

    with Session(engine) as session:
        row = session.execute(
            text(
                "SELECT count(*) FROM attempt_question_orders "
                "WHERE attempt_id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        ).scalar_one()

    assert row == 4