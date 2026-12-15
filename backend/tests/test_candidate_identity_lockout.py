"""Issue #90 focused tests for invitation-scoped identity lockout.

The policy is exercised against a real SQLAlchemy session with foreign keys
enforced, so the invitation resolution and the counter persistence are the
production path.

What SQLite can and cannot prove here
-------------------------------------
SQLite ignores ``FOR UPDATE``, so these tests prove the *policy*: the threshold,
the duration, the reset rule, per-invitation independence, and persistence.
They do not prove serialization. ``test_candidate_identity_lockout_postgres.py``
proves that against real PostgreSQL, where the row lock actually blocks.

PRD rules under test: FR-11 (page 7), section 9 (page 12), section 11.3 item 3
(page 13), DD-07 (page 16), NFR-08 (page 13).
"""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.schemas.candidate_identity_verification import (
    CandidateIdentityInputError,
    CandidateIdentityVerificationOutcome as Outcome,
    CandidateIdentityVerificationRequest,
)
from app.services.candidate_identity_lockout import (
    IDENTITY_LOCKOUT_DURATION,
    IDENTITY_LOCKOUT_DURATION_SECONDS,
    IDENTITY_LOCKOUT_THRESHOLD,
    verify_candidate_identity_with_lockout,
)
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _prepare_sqlite(engine) -> None:
    """Create the schema, working around two SQLite-only incompatibilities."""

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import AttemptEvent, ExamQuestionOption

    column = AttemptEvent.__table__.c.event_metadata
    original_default = column.server_default
    option_index = next(
        (index for index in ExamQuestionOption.__table__.indexes
         if index.name == "uq_exam_question_options_one_correct"),
        None,
    )
    column.server_default = None
    if option_index is not None:
        ExamQuestionOption.__table__.indexes.discard(option_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        column.server_default = original_default
        if option_index is not None:
            ExamQuestionOption.__table__.indexes.add(option_index)


@pytest.fixture
def db():
    """Isolated in-memory SQLite DB with FK enforcement; no production DB."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _prepare_sqlite(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def clock(at: datetime):
    return lambda: at


def make_hr(db: Session) -> User:
    user = User(
        id=1, username="hr", password_hash="hash",
        first_name="Test", last_name="HR", position="Recruiter",
    )
    db.add(user)
    db.flush()
    return user


def make_exam(
    db: Session,
    hr: User,
    *,
    exam_id: int = 1,
    name: str = "Backend Exam",
    status: ExamStatus = ExamStatus.PUBLISHED,
    available_from: datetime | None = None,
    available_until: datetime | None = None,
) -> Exam:
    exam = Exam(
        id=exam_id,
        name=name,
        status=status,
        duration_minutes=25,
        available_from=available_from if available_from is not None else NOW - DAY,
        available_until=available_until if available_until is not None else NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_candidate(
    db: Session,
    *,
    candidate_id: int = 1,
    first_name: str = "Sara",
    last_name: str = "Ahmadi",
    email: str | None = "sara@example.com",
    phone: str | None = "+989121234567",
) -> Candidate:
    candidate = Candidate(
        id=candidate_id,
        first_name=first_name,
        last_name=last_name,
        email=email,
        phone=phone,
    )
    db.add(candidate)
    db.flush()
    return candidate


def make_invitation(
    db: Session,
    exam: Exam,
    candidate: Candidate,
    *,
    invitation_id: int = 1,
    token: str | None = None,
    status: InvitationStatus = InvitationStatus.PENDING,
    expires_at: datetime | None = None,
) -> tuple[ExamInvitation, str]:
    raw = token or generate_invitation_token()
    invitation = ExamInvitation(
        id=invitation_id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw),
        status=status,
        created_at=NOW - 2 * DAY,
        expires_at=expires_at if expires_at is not None else NOW + DAY,
    )
    db.add(invitation)
    db.flush()
    return invitation, raw


def make_request(
    token: str,
    *,
    email: str | None = None,
    phone: str | None = None,
    phone_region: str | None = None,
) -> CandidateIdentityVerificationRequest:
    return CandidateIdentityVerificationRequest(
        token=token, email=email, phone=phone, phone_region=phone_region
    )


def wrong(token: str) -> CandidateIdentityVerificationRequest:
    """A submission that fails the match for the seeded candidate."""

    return make_request(token, email="wrong@example.com", phone="+989351112233")


def right(token: str) -> CandidateIdentityVerificationRequest:
    """A submission that matches the seeded candidate."""

    return make_request(token, email="sara@example.com", phone="+989121234567")


def verify(db: Session, request, at: datetime = NOW):
    return verify_candidate_identity_with_lockout(db, request, now_fn=clock(at))


def seed(db: Session):
    """One published exam, one candidate with both identifiers, one invitation."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(db, exam, candidate)
    db.commit()
    return hr, exam, candidate, invitation, raw


def reload_invitation(db: Session, invitation_id: int) -> ExamInvitation:
    db.expire_all()
    invitation = db.get(ExamInvitation, invitation_id)
    assert invitation is not None
    return invitation


# ---------------------------------------------------------------------------
# Policy constants
# ---------------------------------------------------------------------------


def test_policy_constants_match_the_prd() -> None:
    """FR-11 and DD-07: five failures, fifteen minutes."""

    assert IDENTITY_LOCKOUT_THRESHOLD == 5
    assert IDENTITY_LOCKOUT_DURATION_SECONDS == 900
    assert IDENTITY_LOCKOUT_DURATION == timedelta(minutes=15)


# ---------------------------------------------------------------------------
# First through fourth failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("attempt_number", [1, 2, 3, 4])
def test_failures_below_the_threshold_increment_without_locking(db, attempt_number):
    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(attempt_number):
        result = verify(db, wrong(raw))
        db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert result.response.outcome is Outcome.MISMATCH
    assert result.is_locked is False
    assert result.locked_until is None
    assert persisted.failed_identity_attempts == attempt_number
    assert persisted.identity_locked_until is None


def test_counter_increments_one_per_failed_attempt(db):
    hr, exam, candidate, invitation, raw = seed(db)

    counts = []
    for _ in range(4):
        verify(db, wrong(raw))
        db.commit()
        counts.append(reload_invitation(db, invitation.id).failed_identity_attempts)

    assert counts == [1, 2, 3, 4]


# ---------------------------------------------------------------------------
# The fifth failure activates the lock
# ---------------------------------------------------------------------------


def test_fifth_failure_activates_a_fifteen_minute_lock(db):
    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(4):
        verify(db, wrong(raw))
        db.commit()

    result = verify(db, wrong(raw))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    # The attempt that reaches the threshold reports the lock itself, with the
    # full remaining duration measured on the server clock.
    assert result.response.outcome is Outcome.LOCKED
    assert result.response.retry_after_seconds == 900
    assert result.is_locked is True
    assert persisted.failed_identity_attempts == 5
    assert persisted.identity_locked_until is not None
    # Exactly 900 seconds from the server clock.
    assert persisted.identity_locked_until.replace(tzinfo=timezone.utc) == (
        NOW + timedelta(seconds=900)
    )


def test_lock_expiry_uses_the_server_clock_not_wall_time(db):
    """A different injected clock moves the expiry with it."""

    hr, exam, candidate, invitation, raw = seed(db)
    later = NOW + timedelta(hours=3)

    for _ in range(4):
        verify(db, wrong(raw), at=later)
        db.commit()
    verify(db, wrong(raw), at=later)
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.identity_locked_until.replace(tzinfo=timezone.utc) == (
        later + timedelta(seconds=900)
    )


# ---------------------------------------------------------------------------
# Attempts during an active lock
# ---------------------------------------------------------------------------


def lock_invitation(db: Session, raw: str) -> None:
    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        verify(db, wrong(raw))
        db.commit()


def test_attempt_during_active_lock_is_rejected(db):
    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    result = verify(db, wrong(raw), at=NOW + timedelta(minutes=1))

    assert result.response.outcome is Outcome.LOCKED
    assert result.response.retry_after_seconds == 840
    assert result.is_locked is True


def test_correct_credentials_are_rejected_during_an_active_lock(db):
    """FR-11 locks the link, so even a correct match cannot start it."""

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    result = verify(db, right(raw), at=NOW + timedelta(minutes=1))

    assert result.response.outcome is Outcome.LOCKED
    assert result.response.retry_after_seconds == 840
    assert result.verified is False
    assert result.is_locked is True


def test_locked_attempts_do_not_increment_the_counter(db):
    """A rejected locked attempt is not a new guess, so it is not counted."""

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    for minute in range(1, 6):
        verify(db, wrong(raw), at=NOW + timedelta(minutes=minute))
        db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD


def test_correct_credentials_do_not_clear_the_lock_early(db):
    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    verify(db, right(raw), at=NOW + timedelta(minutes=1))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.identity_locked_until is not None
    assert persisted.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD


def test_request_is_rejected_throughout_the_lock_and_eligible_after_expiry(db):
    """Issue #90 acceptance: rejected for the full 900s, then no longer locked."""

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    # Every minute inside the window is still locked, and the remaining time
    # reported is the server's own countdown, not the candidate's.
    for minute in range(1, 15):
        result = verify(db, right(raw), at=NOW + timedelta(minutes=minute))
        assert result.is_locked is True
        assert result.response.outcome is Outcome.LOCKED
        assert result.response.retry_after_seconds == 900 - minute * 60

    # One second before expiry: still locked.
    just_before = verify(db, right(raw), at=NOW + timedelta(seconds=899))
    assert just_before.is_locked is True

    # Exactly at expiry: no longer locked, and the lock is not reported.
    at_expiry = verify(db, right(raw), at=NOW + timedelta(seconds=900))
    assert at_expiry.is_locked is False
    assert at_expiry.locked_until is None

    # Well after expiry: still not locked.
    after = verify(db, right(raw), at=NOW + timedelta(minutes=30))
    assert after.is_locked is False


def test_failure_immediately_after_expiry_starts_a_new_lock(db):
    """A failure at the instant the lock expires re-locks the invitation.

    The counter is deliberately not reset when the lock expires, so the first
    attempt after expiry is already the sixth consecutive failure and must lock
    again straight away. Expiry buys the candidate one attempt, not a fresh
    budget of five.

    This is the edge the PRD leaves open: FR-11 fixes the threshold and the
    duration but says nothing about the state after the fifteen minutes elapse.
    The chosen reading is that the lock lapses and the run of failures continues.
    """

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    locked = reload_invitation(db, invitation.id)
    assert locked.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD
    assert locked.identity_locked_until is not None
    original_expiry = locked.identity_locked_until.replace(tzinfo=timezone.utc)
    assert original_expiry == NOW + timedelta(seconds=900)

    # Exactly at expiry: the lock has lapsed, so the attempt is evaluated.
    relock_at = NOW + timedelta(seconds=900)
    result = verify(db, wrong(raw), at=relock_at)
    db.commit()

    # The response reports the new lock with its full duration.
    assert result.response.outcome is Outcome.LOCKED
    assert result.response.retry_after_seconds == 900
    assert result.is_locked is True

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD + 1
    assert persisted.identity_locked_until is not None

    # The new lock runs from the new server time, not from the original start.
    new_expiry = persisted.identity_locked_until.replace(tzinfo=timezone.utc)
    assert new_expiry == relock_at + timedelta(seconds=900)
    assert new_expiry == NOW + timedelta(seconds=1800)
    assert new_expiry > original_expiry


def test_new_lock_after_expiry_rejects_attempts_again(db):
    """The re-applied lock behaves like the first one, not like a lapsed lock."""

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)
    relock_at = NOW + timedelta(seconds=900)

    verify(db, wrong(raw), at=relock_at)
    db.commit()

    # Correct credentials are still refused inside the new window.
    blocked = verify(db, right(raw), at=relock_at + timedelta(minutes=1))
    assert blocked.response.outcome is Outcome.LOCKED
    assert blocked.response.retry_after_seconds == 840
    assert blocked.is_locked is True

    # And the counter does not move while the new lock is active.
    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD + 1

    # The new window also lasts the full 900 seconds.
    still_locked = verify(db, right(raw), at=relock_at + timedelta(seconds=899))
    assert still_locked.is_locked is True
    eligible = verify(db, right(raw), at=relock_at + timedelta(seconds=900))
    assert eligible.is_locked is False


# ---------------------------------------------------------------------------
# Successful verification resets the counter
# ---------------------------------------------------------------------------


def test_success_resets_the_consecutive_failure_counter(db):
    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(4):
        verify(db, wrong(raw))
        db.commit()
    assert reload_invitation(db, invitation.id).failed_identity_attempts == 4

    result = verify(db, right(raw))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert result.response.outcome is Outcome.VERIFIED
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_success_on_a_clean_invitation_keeps_the_counter_at_zero(db):
    hr, exam, candidate, invitation, raw = seed(db)

    verify(db, right(raw))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_failures_after_a_success_start_a_new_run(db):
    """Consecutive means a success breaks the run (FR-11, section 11.3)."""

    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(4):
        verify(db, wrong(raw))
        db.commit()
    verify(db, right(raw))
    db.commit()

    # Four more failures must not lock: the earlier run was broken.
    for _ in range(4):
        verify(db, wrong(raw))
        db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 4
    assert persisted.identity_locked_until is None


def test_success_after_lock_expiry_clears_the_counter(db):
    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    result = verify(db, right(raw), at=NOW + timedelta(minutes=16))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert result.response.outcome is Outcome.VERIFIED
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


# ---------------------------------------------------------------------------
# Per-invitation independence
# ---------------------------------------------------------------------------


def test_two_invitations_for_one_candidate_keep_independent_counters(db):
    """Lockout is scoped to the invitation, not the global Candidate."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    inv_one, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    inv_two, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    lock_invitation(db, raw_one)

    first = reload_invitation(db, inv_one.id)
    second = reload_invitation(db, inv_two.id)
    assert first.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD
    assert first.identity_locked_until is not None
    assert second.failed_identity_attempts == 0
    assert second.identity_locked_until is None


def test_locked_invitation_does_not_block_the_candidates_other_invitation(db):
    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    inv_one, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    inv_two, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    lock_invitation(db, raw_one)

    blocked = verify(db, right(raw_one), at=NOW + timedelta(minutes=1))
    allowed = verify(db, right(raw_two), at=NOW + timedelta(minutes=1))
    db.commit()

    assert blocked.is_locked is True
    assert blocked.response.outcome is Outcome.LOCKED
    assert allowed.is_locked is False
    assert allowed.response.outcome is Outcome.VERIFIED


def test_failures_on_one_invitation_do_not_count_towards_another(db):
    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    inv_one, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    inv_two, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    for _ in range(4):
        verify(db, wrong(raw_one))
        db.commit()
    for _ in range(4):
        verify(db, wrong(raw_two))
        db.commit()

    assert reload_invitation(db, inv_one.id).failed_identity_attempts == 4
    assert reload_invitation(db, inv_two.id).failed_identity_attempts == 4
    assert reload_invitation(db, inv_one.id).identity_locked_until is None
    assert reload_invitation(db, inv_two.id).identity_locked_until is None


# ---------------------------------------------------------------------------
# Persistence across sessions
# ---------------------------------------------------------------------------


def test_lockout_survives_a_new_database_session(tmp_path: Path):
    """State lives in the database, so a fresh connection sees the same lock."""

    database = tmp_path / "lockout.db"
    engine = create_engine(f"sqlite:///{database}")
    _prepare_sqlite(engine)

    with Session(engine) as first_session:
        hr = make_hr(first_session)
        exam = make_exam(first_session, hr)
        candidate = make_candidate(first_session)
        invitation, raw = make_invitation(first_session, exam, candidate)
        first_session.commit()

        for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
            verify(first_session, wrong(raw))
            first_session.commit()
        invitation_id = invitation.id

    # A completely separate session on a separate connection.
    with Session(engine) as second_session:
        persisted = second_session.get(ExamInvitation, invitation_id)
        assert persisted is not None
        assert persisted.failed_identity_attempts == IDENTITY_LOCKOUT_THRESHOLD
        assert persisted.identity_locked_until is not None

        # And the policy still holds through that new session.
        result = verify(second_session, right(raw), at=NOW + timedelta(minutes=1))
        assert result.is_locked is True
        assert result.response.outcome is Outcome.LOCKED
        assert result.response.retry_after_seconds == 840

    engine.dispose()


# ---------------------------------------------------------------------------
# Unusable invitations must not touch lockout state
# ---------------------------------------------------------------------------


def test_unknown_token_does_not_create_or_mutate_lockout_state(db):
    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(10):
        result = verify(db, make_request(generate_invitation_token(), email="a@b.com"))
        db.commit()
        assert result.is_locked is False

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_expired_invitation_does_not_consume_a_failed_attempt(db):
    """Section 5.2 puts the window check before identity; it is not a guess."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, expires_at=NOW - timedelta(hours=1)
    )
    db.commit()

    for _ in range(6):
        result = verify(db, wrong(raw))
        db.commit()
        assert result.is_locked is False

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_cancelled_invitation_does_not_consume_a_failed_attempt(db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, status=InvitationStatus.CANCELLED
    )
    db.commit()

    for _ in range(6):
        verify(db, wrong(raw))
        db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_not_yet_active_exam_does_not_consume_a_failed_attempt(db):
    hr = make_hr(db)
    exam = make_exam(db, hr, available_from=NOW + DAY, available_until=NOW + 2 * DAY)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(db, exam, candidate, expires_at=NOW + 2 * DAY)
    db.commit()

    for _ in range(6):
        verify(db, wrong(raw))
        db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_malformed_submission_does_not_consume_a_failed_attempt(db):
    """An input error is not an identity guess, so it must not count."""

    hr, exam, candidate, invitation, raw = seed(db)

    with pytest.raises(CandidateIdentityInputError):
        verify(db, make_request(raw, email="sara@example.com", phone="09121234567"))
    db.commit()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0


# ---------------------------------------------------------------------------
# No attempt creation or modification
# ---------------------------------------------------------------------------


def test_lockout_never_creates_or_modifies_an_attempt(db):
    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        verify(db, wrong(raw))
        db.commit()

    attempts = db.scalars(select(AssessmentAttempt)).all()
    assert attempts == []


def test_lockout_does_not_change_invitation_status(db):
    """FR-11: the invitation stays Not Started during the lock."""

    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    persisted = reload_invitation(db, invitation.id)
    assert persisted.status is InvitationStatus.PENDING


def test_lockout_does_not_change_candidate_contact_details(db):
    hr, exam, candidate, invitation, raw = seed(db)
    lock_invitation(db, raw)

    db.expire_all()
    persisted = db.get(Candidate, candidate.id)
    assert persisted is not None
    assert (persisted.email, persisted.phone) == (
        "sara@example.com", "+989121234567"
    )


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_response_never_reveals_counters_or_lock_details(db):
    """The lockout response carries the outcome and the duration, nothing else."""

    hr, exam, candidate, invitation, raw = seed(db)

    for _ in range(IDENTITY_LOCKOUT_THRESHOLD):
        result = verify(db, wrong(raw))
        db.commit()

    payload = result.response.model_dump_json()
    assert payload == '{"outcome":"Locked","retry_after_seconds":900}'
    for forbidden in (
        "attempt", "counter", "sara", "example.com", "98912", "candidate",
        "token", "invitation", "email", "phone", "locked_until",
    ):
        assert forbidden not in payload.lower()


def test_locked_is_distinguishable_from_a_wrong_identity(db):
    """FR-11: the Frontend must be able to tell a lock from a wrong identifier.

    The two outcomes differ, but the lockout response still reveals nothing
    about which identifier was wrong or how many attempts were made.
    """

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    inv_one, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    inv_two, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    lock_invitation(db, raw_one)

    locked = verify(db, right(raw_one), at=NOW + timedelta(minutes=1))
    wrong_identity = verify(db, wrong(raw_two), at=NOW + timedelta(minutes=1))

    assert locked.is_locked is True
    assert locked.response.outcome is Outcome.LOCKED
    assert locked.response.retry_after_seconds == 840
    assert wrong_identity.is_locked is False
    assert wrong_identity.response.outcome is Outcome.MISMATCH
    assert wrong_identity.response.retry_after_seconds is None
    assert locked.response != wrong_identity.response


def test_input_errors_never_contain_the_token_or_contacts(db):
    hr, exam, candidate, invitation, raw = seed(db)

    with pytest.raises(CandidateIdentityInputError) as error:
        verify(db, make_request(raw, email="sara@example.com", phone="+9800000000"))

    message = str(error.value)
    assert raw not in message
    assert "sara@example.com" not in message


# ---------------------------------------------------------------------------
# Transaction ownership
# ---------------------------------------------------------------------------


def test_service_does_not_commit_or_rollback(db, monkeypatch):
    hr, exam, candidate, invitation, raw = seed(db)

    def forbidden(*args, **kwargs):
        raise AssertionError("the service must not end the caller's transaction")

    monkeypatch.setattr(db, "commit", forbidden)
    monkeypatch.setattr(db, "rollback", forbidden)

    result = verify(db, wrong(raw))

    assert result.response.outcome is Outcome.MISMATCH


def test_counter_is_not_persisted_without_a_caller_commit(db):
    """The service flushes; only the caller's commit makes it durable."""

    hr, exam, candidate, invitation, raw = seed(db)

    verify(db, wrong(raw))
    db.rollback()

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
