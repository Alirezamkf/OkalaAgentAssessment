"""Issue #90 PostgreSQL integration tests: persistence and concurrency.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE90_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
``verify_candidate_identity_with_lockout`` reads, increments and writes
``exam_invitations.failed_identity_attempts`` under ``SELECT ... FOR UPDATE``.
SQLite ignores that clause entirely, so a green SQLite suite says nothing about
whether concurrent failures can bypass the five-failure threshold: two requests
could both read four and both write five, reporting five failures while only one
was counted.

Only a real PostgreSQL server with independent connections can show that the
second transaction blocks on the row lock, then re-reads the committed counter
instead of acting on its own stale copy.

What is proved here
-------------------
* Concurrent failures for one invitation never lose an increment, so the
  threshold is reached at exactly five and not later.
* Concurrent failures cannot leave the invitation unlocked after five.
* The lock and the counter survive a new connection (application restart).
* The lock expiry is stored as a timezone-aware instant.
* Two invitations for one candidate stay independent under concurrency.
"""

import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.models.exam_invitation import ExamInvitation, InvitationStatus
from app.schemas.candidate_identity_verification import (
    CandidateIdentityVerificationOutcome as Outcome,
    CandidateIdentityVerificationRequest,
)
from app.services.candidate_identity_lockout import (
    IDENTITY_LOCKOUT_THRESHOLD,
    verify_candidate_identity_with_lockout,
)
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

PG_URL_ENV = "ISSUE90_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
PREFIX = "ISSUE90_"


@pytest.fixture
def engine():
    engine = create_engine(POSTGRES_URL, pool_size=8, max_overflow=0)
    try:
        yield engine
    finally:
        engine.dispose()


def cleanup(connection) -> None:
    """Remove this suite's rows, children before parents."""

    connection.execute(
        text(
            "DELETE FROM assessment_attempts WHERE exam_invitation_id IN ("
            "SELECT id FROM exam_invitations WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix))"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM exam_invitations WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix)"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM exam_question_options WHERE exam_question_id IN ("
            "SELECT id FROM exam_questions WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix))"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text(
            "DELETE FROM exam_questions WHERE exam_id IN ("
            "SELECT id FROM exams WHERE name LIKE :prefix)"
        ),
        {"prefix": f"{PREFIX}%"},
    )
    connection.execute(
        text("DELETE FROM exams WHERE name LIKE :prefix"), {"prefix": f"{PREFIX}%"}
    )
    connection.execute(
        text("DELETE FROM candidates WHERE first_name = :marker"),
        {"marker": PREFIX.strip("_")},
    )
    connection.execute(
        text("DELETE FROM hr_users WHERE username LIKE :prefix"),
        {"prefix": f"issue90_%"},
    )


@pytest.fixture
def hr_user_id(engine):
    username = f"issue90_hr_{os.getpid()}_{threading.get_ident()}"

    with engine.begin() as connection:
        cleanup(connection)
        hr_id = connection.execute(
            text(
                "INSERT INTO hr_users (username, password_hash, first_name, "
                "last_name, position) VALUES (:u, 'hash', 'A', 'B', 'Recruiter') "
                "RETURNING id"
            ),
            {"u": username},
        ).scalar_one()

    try:
        yield hr_id
    finally:
        with engine.begin() as connection:
            cleanup(connection)


def make_exam(engine, hr_user_id: int, *, name: str) -> int:
    with engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO exams (name, status, duration_minutes, available_from, "
                "available_until, created_by_hr_user_id) VALUES "
                "(:name, 'Published', 25, :frm, :until, :hr) RETURNING id"
            ),
            {
                "name": f"{PREFIX}{name}",
                "frm": NOW - DAY,
                "until": NOW + DAY,
                "hr": hr_user_id,
            },
        ).scalar_one()


def make_candidate(engine) -> int:
    with engine.begin() as connection:
        return connection.execute(
            text(
                "INSERT INTO candidates (first_name, last_name, email, phone) "
                "VALUES (:f, 'Ahmadi', 'sara@example.com', '+989121234567') "
                "RETURNING id"
            ),
            {"f": PREFIX.strip("_")},
        ).scalar_one()


def make_invitation(engine, exam_id: int, candidate_id: int) -> tuple[int, str]:
    raw = generate_invitation_token()
    with engine.begin() as connection:
        invitation_id = connection.execute(
            text(
                "INSERT INTO exam_invitations (candidate_id, exam_id, token_hash, "
                "status, created_at, expires_at) VALUES "
                "(:c, :e, :h, 'Pending', :created, :expires) RETURNING id"
            ),
            {
                "c": candidate_id,
                "e": exam_id,
                "h": hash_invitation_token(raw),
                "created": NOW - 2 * DAY,
                "expires": NOW + DAY,
            },
        ).scalar_one()
    return invitation_id, raw


def wrong(token: str) -> CandidateIdentityVerificationRequest:
    return CandidateIdentityVerificationRequest(
        token=token, email="wrong@example.com", phone="+989351112233"
    )


def right(token: str) -> CandidateIdentityVerificationRequest:
    return CandidateIdentityVerificationRequest(
        token=token, email="sara@example.com", phone="+989121234567"
    )


def clock(at: datetime):
    return lambda: at


def read_state(engine, invitation_id: int) -> tuple[int, datetime | None, str]:
    with engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT failed_identity_attempts, identity_locked_until, status "
                "FROM exam_invitations WHERE id = :i"
            ),
            {"i": invitation_id},
        ).one()
    return row[0], row[1], row[2]


def run_concurrently(engine, raw_token: str, attempts: int, at: datetime):
    """Fire ``attempts`` failures at one invitation, released together."""

    outcomes: list[str] = []
    barrier = threading.Barrier(attempts)
    lock = threading.Lock()

    def attempt() -> None:
        session = Session(engine, expire_on_commit=False)
        try:
            barrier.wait(timeout=15)
            result = verify_candidate_identity_with_lockout(
                session, wrong(raw_token), now_fn=clock(at)
            )
            session.commit()
            outcome = (
                "locked" if result.is_locked
                else str(result.response.outcome.value)
            )
        except Exception as exc:  # noqa: BLE001 - surfaced in the assertion
            session.rollback()
            outcome = f"error:{type(exc).__name__}"
        finally:
            session.close()

        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=attempt) for _ in range(attempts)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return outcomes


def test_concurrent_failures_never_lose_an_increment(engine, hr_user_id) -> None:
    """Ten simultaneous failures must reach the threshold, not fall short of it.

    Without the row lock each transaction would read the same starting value and
    the increments would overwrite each other, so the counter would land below
    five and the invitation would never lock.

    The counter settles at exactly five, not ten: the five requests that arrive
    after the lock is applied are rejected without being counted, because a
    request refused by the lock was never evaluated against the candidate. The
    split is deterministic, since the row lock serializes all ten.
    """

    exam_id = make_exam(engine, hr_user_id, name="concurrent_increments")
    candidate_id = make_candidate(engine)
    invitation_id, raw = make_invitation(engine, exam_id, candidate_id)

    outcomes = run_concurrently(engine, raw, 10, NOW)

    assert not [o for o in outcomes if o.startswith("error:")], outcomes
    attempts, locked_until, status = read_state(engine, invitation_id)
    assert attempts == IDENTITY_LOCKOUT_THRESHOLD, outcomes
    assert locked_until is not None
    assert status == InvitationStatus.PENDING.value

    # Four counted failures, one that applied the lock, five refused by it.
    assert outcomes.count("Mismatch") == IDENTITY_LOCKOUT_THRESHOLD - 1, outcomes
    assert outcomes.count("locked") == 10 - (IDENTITY_LOCKOUT_THRESHOLD - 1), outcomes


def test_concurrent_failures_cannot_bypass_the_threshold(engine, hr_user_id) -> None:
    """Five simultaneous failures must lock, exactly once, at five."""

    exam_id = make_exam(engine, hr_user_id, name="concurrent_threshold")
    candidate_id = make_candidate(engine)
    invitation_id, raw = make_invitation(engine, exam_id, candidate_id)

    outcomes = run_concurrently(engine, raw, IDENTITY_LOCKOUT_THRESHOLD, NOW)

    assert not [o for o in outcomes if o.startswith("error:")], outcomes
    attempts, locked_until, _ = read_state(engine, invitation_id)
    assert attempts == IDENTITY_LOCKOUT_THRESHOLD, outcomes
    assert locked_until is not None
    # Exactly one of the five observed the lock being applied by its own write.
    assert outcomes.count("locked") == 1, outcomes


def test_concurrent_correct_requests_are_rejected_while_locked(
    engine, hr_user_id
) -> None:
    """Once locked, concurrent correct credentials still cannot get through."""

    exam_id = make_exam(engine, hr_user_id, name="concurrent_locked")
    candidate_id = make_candidate(engine)
    invitation_id, raw = make_invitation(engine, exam_id, candidate_id)

    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        with Session(engine) as session:
            verify_candidate_identity_with_lockout(
                session, wrong(raw), now_fn=clock(NOW)
            )
            session.commit()

    results: list[bool] = []
    barrier = threading.Barrier(4)
    lock = threading.Lock()

    def attempt() -> None:
        session = Session(engine, expire_on_commit=False)
        try:
            barrier.wait(timeout=15)
            result = verify_candidate_identity_with_lockout(
                session, right(raw), now_fn=clock(NOW + timedelta(minutes=2))
            )
            session.commit()
            verified = result.response.outcome is Outcome.VERIFIED
        except Exception:  # noqa: BLE001
            session.rollback()
            verified = True  # a crash must not be mistaken for a pass
        finally:
            session.close()
        with lock:
            results.append(verified)

    threads = [threading.Thread(target=attempt) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert results == [False, False, False, False]
    attempts, locked_until, _ = read_state(engine, invitation_id)
    assert attempts == IDENTITY_LOCKOUT_THRESHOLD
    assert locked_until is not None


def test_lockout_persists_across_connections(engine, hr_user_id) -> None:
    """Application restart: a brand new connection sees the same lock."""

    exam_id = make_exam(engine, hr_user_id, name="persistence")
    candidate_id = make_candidate(engine)
    invitation_id, raw = make_invitation(engine, exam_id, candidate_id)

    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        with Session(engine) as session:
            verify_candidate_identity_with_lockout(
                session, wrong(raw), now_fn=clock(NOW)
            )
            session.commit()

    # A separate engine, i.e. a separate pool and connections.
    fresh = create_engine(POSTGRES_URL)
    try:
        with Session(fresh) as session:
            invitation = session.get(ExamInvitation, invitation_id)
            assert invitation is not None
            assert invitation.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD
            assert invitation.identity_locked_until is not None

            result = verify_candidate_identity_with_lockout(
                session, right(raw), now_fn=clock(NOW + timedelta(minutes=1))
            )
            assert result.is_locked is True
            assert result.response.outcome is Outcome.MISMATCH
    finally:
        fresh.dispose()


def test_lock_expiry_is_stored_as_an_aware_instant(engine, hr_user_id) -> None:
    """timestamptz round-trips with its offset, so comparisons stay correct."""

    exam_id = make_exam(engine, hr_user_id, name="aware_expiry")
    candidate_id = make_candidate(engine)
    invitation_id, raw = make_invitation(engine, exam_id, candidate_id)

    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        with Session(engine) as session:
            verify_candidate_identity_with_lockout(
                session, wrong(raw), now_fn=clock(NOW)
            )
            session.commit()

    with Session(engine) as session:
        invitation = session.get(ExamInvitation, invitation_id)
        assert invitation is not None
        stored = invitation.identity_locked_until
        assert stored is not None
        assert stored.tzinfo is not None
        assert stored == NOW + timedelta(seconds=900)


def test_two_invitations_stay_independent_under_concurrency(engine, hr_user_id) -> None:
    """Locking one invitation must not lock the candidate's other invitation."""

    exam_one = make_exam(engine, hr_user_id, name="independent_one")
    exam_two = make_exam(engine, hr_user_id, name="independent_two")
    candidate_id = make_candidate(engine)
    inv_one, raw_one = make_invitation(engine, exam_one, candidate_id)
    inv_two, raw_two = make_invitation(engine, exam_two, candidate_id)

    run_concurrently(engine, raw_one, IDENTITY_LOCKOUT_THRESHOLD, NOW)

    attempts_one, locked_one, _ = read_state(engine, inv_one)
    attempts_two, locked_two, _ = read_state(engine, inv_two)
    assert attempts_one == IDENTITY_LOCKOUT_THRESHOLD
    assert locked_one is not None
    assert attempts_two == 0
    assert locked_two is None

    with Session(engine) as session:
        result = verify_candidate_identity_with_lockout(
            session, right(raw_two), now_fn=clock(NOW + timedelta(minutes=1))
        )
        session.commit()
    assert result.response.outcome is Outcome.VERIFIED
