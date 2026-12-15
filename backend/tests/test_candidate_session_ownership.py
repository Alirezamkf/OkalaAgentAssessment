"""Issue #144: browser-session ownership keyed on ``session_id``.

These are service-level tests for ``app.services.candidate_reentry``. They run
against a real SQLite database built from the ORM metadata, so the row lock,
the persisted hash column, and the event rows are exercised rather than faked.

What is being pinned here
-------------------------
Issue #144 makes ``session_id`` the authoritative browser-session ownership key
and stores only its SHA-256 hash in ``assessment_attempts.active_session_id_hash``.
The tests below cover the four things that can go wrong with that:

* the wrong browser is admitted (ownership is not actually enforced),
* the right browser is locked out (the comparison is too strict or unstable),
* two browsers both win (the decision is not atomic),
* ownership material leaks (the raw id or the hash reaches a response, a log, or
  an event).

The ``Reentered`` event is pinned separately, because the issue requires that a
successful re-entry records it while retries do not duplicate it.
"""

import logging
import uuid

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
    AttemptEvent,
    AttemptEventType,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.services import candidate_reentry
from app.services.candidate_reentry import (
    AttemptNotEligibleForReentryError,
    AttemptNotEligibleForSessionError,
    SessionClaimedError,
    SessionIdRejectedError,
    SessionOwnershipOutcome,
    establish_session,
    heartbeat_session,
    hash_session_id,
    is_session_expired,
    is_well_formed_owner_hash,
    release_session,
    reenter_session,
    session_id_matches_hash,
)

NOW = __import__("datetime").datetime(2026, 12, 6, 9, 0, tzinfo=__import__("datetime").timezone.utc)
DAY = __import__("datetime").timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import ExamQuestionOption

    column = AttemptEvent.__table__.c.event_metadata
    original_default = column.server_default
    option_index = next(
        (
            index
            for index in ExamQuestionOption.__table__.indexes
            if index.name == "uq_exam_question_options_one_correct"
        ),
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

    with Session(engine) as session:
        yield session
    engine.dispose()


def seed_attempt(db, *, status=AttemptStatus.NOT_STARTED, deadline_at=None):
    """Persist one attempt with the minimum related rows."""

    hr = User(
        id=1,
        username="hr",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        id=1,
        name="Ownership Exam",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    candidate = Candidate(
        id=1,
        first_name="Sara",
        last_name="Ahmadi",
        email="sara@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()
    invitation = ExamInvitation(
        id=1,
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash="a" * 64,
        status=InvitationStatus.PENDING,
        created_at=NOW - DAY,
        expires_at=NOW + DAY,
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()
    in_progress = status is AttemptStatus.IN_PROGRESS
    attempt = AssessmentAttempt(
        id=1,
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=NOW - __import__("datetime").timedelta(minutes=5) if in_progress else None,
        deadline_at=deadline_at
        if deadline_at is not None
        else (NOW + __import__("datetime").timedelta(minutes=20) if in_progress else None),
        current_question_position=2 if in_progress else None,
    )
    db.add(attempt)
    db.commit()
    return attempt


def attempt_row(db):
    return db.scalar(select(AssessmentAttempt).where(AssessmentAttempt.id == 1))


def events(db):
    return list(
        db.scalars(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == 1)
            .order_by(AttemptEvent.occurred_at, AttemptEvent.id)
        ).all()
    )


def event_types(db):
    return [row.event_type for row in events(db)]


# ---------------------------------------------------------------------------
# The hash: canonical, stable, and one-way
# ---------------------------------------------------------------------------


def test_the_owner_hash_is_the_sha256_of_the_canonical_session_id():
    session_id = uuid.uuid4()

    import hashlib

    expected = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()

    assert hash_session_id(session_id) == expected
    assert hash_session_id(str(session_id)) == expected


def test_the_same_session_id_presented_differently_hashes_the_same():
    """A retry must not look like a different browser.

    ``UUID`` normalises case, braces, and the urn prefix, so all of these are the
    same browser session and must produce one owner hash.
    """

    session_id = uuid.uuid4()
    canonical = str(session_id)

    assert hash_session_id(session_id) == hash_session_id(canonical)
    assert hash_session_id(canonical.upper()) == hash_session_id(canonical)
    assert hash_session_id("{" + canonical + "}") == hash_session_id(canonical)
    assert hash_session_id("urn:uuid:" + canonical) == hash_session_id(canonical)


def test_the_owner_hash_is_64_lowercase_hex_characters():
    value = hash_session_id(uuid.uuid4())

    assert len(value) == 64
    assert value == value.lower()
    assert set(value) <= set("0123456789abcdef")


def test_the_owner_hash_does_not_contain_the_session_id():
    session_id = uuid.uuid4()

    assert str(session_id) not in hash_session_id(session_id)


def test_two_browsers_produce_different_owner_hashes():
    assert hash_session_id(uuid.uuid4()) != hash_session_id(uuid.uuid4())


@pytest.mark.parametrize(
    "value",
    [None, "", "not-a-uuid", "12345", 12345, 1.5, True, object(), [], {}],
)
def test_an_unusable_session_id_cannot_be_hashed(value):
    with pytest.raises(SessionIdRejectedError):
        hash_session_id(value)


def test_the_rejection_carries_no_input():
    """A refused value must not be echoed back through the error."""

    with pytest.raises(SessionIdRejectedError) as excinfo:
        hash_session_id("secret-looking-value")

    assert "secret-looking-value" not in str(excinfo.value)


@pytest.mark.parametrize(
    "value",
    [None, "", "A" * 64, "a" * 63, "a" * 65, "g" * 64, 123, object()],
)
def test_a_malformed_owner_hash_is_recognized(value):
    assert is_well_formed_owner_hash(value) is False


def test_a_real_owner_hash_is_recognized():
    assert is_well_formed_owner_hash(hash_session_id(uuid.uuid4())) is True


def test_the_owner_session_matches_its_hash():
    session_id = uuid.uuid4()

    assert session_id_matches_hash(session_id, hash_session_id(session_id)) is True


def test_a_different_session_does_not_match():
    stored = hash_session_id(uuid.uuid4())

    assert session_id_matches_hash(uuid.uuid4(), stored) is False


@pytest.mark.parametrize("stored", [None, "", "not-a-hash", "A" * 64, "a" * 63])
def test_the_comparison_fails_closed_on_an_unusable_stored_hash(stored):
    assert session_id_matches_hash(uuid.uuid4(), stored) is False


@pytest.mark.parametrize("presented", [None, "", "not-a-uuid", 123, object()])
def test_the_comparison_fails_closed_on_an_unusable_session_id(presented):
    assert session_id_matches_hash(presented, hash_session_id(uuid.uuid4())) is False


def test_the_comparison_uses_a_constant_time_primitive(monkeypatch):
    calls = []

    def record(left, right):
        calls.append((left, right))
        return left == right

    monkeypatch.setattr(candidate_reentry.secrets, "compare_digest", record)

    session_id = uuid.uuid4()
    session_id_matches_hash(session_id, hash_session_id(session_id))

    assert calls, "the digest comparison must go through secrets.compare_digest"


# ---------------------------------------------------------------------------
# Deadline eligibility
# ---------------------------------------------------------------------------


def test_a_deadline_in_the_future_is_not_expired():
    assert is_session_expired(NOW + DAY, NOW) is False


def test_a_reached_deadline_is_expired():
    assert is_session_expired(NOW, NOW) is True
    assert is_session_expired(NOW - DAY, NOW) is True


def test_a_missing_deadline_is_treated_as_expired():
    assert is_session_expired(None, NOW) is True


def test_a_naive_deadline_is_read_as_utc():
    naive = NOW.replace(tzinfo=None)

    assert is_session_expired(naive + DAY, NOW) is False
    assert is_session_expired(naive, NOW) is True


# ---------------------------------------------------------------------------
# Claiming: the first browser wins, and only the hash is stored
# ---------------------------------------------------------------------------


def test_the_first_call_claims_an_unowned_attempt(db):
    seed_attempt(db)
    session_id = uuid.uuid4()

    claim = establish_session(db, 1, session_id, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert claim.attempt_id == 1
    assert claim.owner_hash_persisted is True


def test_only_the_hash_is_persisted_never_the_session_id(db):
    seed_attempt(db)
    session_id = uuid.uuid4()

    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    stored = attempt_row(db).active_session_id_hash
    assert stored == hash_session_id(session_id)
    assert str(session_id) not in stored


def test_the_claim_carries_no_ownership_material(db):
    seed_attempt(db)

    claim = establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    rendered = repr(claim)
    assert "active_session_id_hash" not in rendered
    assert not hasattr(claim, "session_id")
    assert not hasattr(claim, "owner_hash")


def test_the_handoff_is_available_before_the_attempt_starts(db):
    seed_attempt(db, status=AttemptStatus.NOT_STARTED)

    claim = establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED


def test_the_handoff_is_available_while_the_attempt_is_in_progress(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)

    claim = establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_terminal_attempt_cannot_hold_a_session(db, status):
    seed_attempt(db, status=status)

    with pytest.raises(AttemptNotEligibleForSessionError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash is None


def test_an_in_progress_attempt_past_its_deadline_cannot_hold_a_session(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS, deadline_at=NOW - DAY)

    with pytest.raises(AttemptNotEligibleForSessionError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash is None


def test_a_missing_attempt_is_refused(db):
    with pytest.raises(AttemptNotEligibleForSessionError):
        establish_session(db, 999, uuid.uuid4(), now_fn=lambda: NOW)


def test_the_handoff_takes_the_row_lock_before_deciding(db, monkeypatch):
    seed_attempt(db)
    locked = []

    original = candidate_reentry._lock_attempt

    def record(session, attempt_id):
        locked.append(attempt_id)
        return original(session, attempt_id)

    monkeypatch.setattr(candidate_reentry, "_lock_attempt", record)

    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert locked == [1]


def test_the_handoff_does_not_commit_or_roll_back(db):
    seed_attempt(db)
    calls = []

    @event.listens_for(db, "before_commit")
    def before_commit(_session):
        calls.append("commit")

    @event.listens_for(db, "after_rollback")
    def after_rollback(_session):
        calls.append("rollback")

    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert calls == []


def test_an_unowned_attempt_refuses_an_unusable_session_id_without_writing(db):
    seed_attempt(db)

    with pytest.raises(SessionIdRejectedError):
        establish_session(db, 1, "not-a-uuid", now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash is None
    assert events(db) == []


def test_the_attempt_stays_claimable_after_a_refused_session_id(db):
    seed_attempt(db)

    with pytest.raises(SessionIdRejectedError):
        establish_session(db, 1, None, now_fn=lambda: NOW)

    claim = establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)
    assert claim.outcome is SessionOwnershipOutcome.CLAIMED


# ---------------------------------------------------------------------------
# Same browser: webcam, screen, and retries are one session
# ---------------------------------------------------------------------------


def test_the_webcam_and_screen_requests_share_one_session_id(db):
    seed_attempt(db)
    session_id = uuid.uuid4()

    first = establish_session(db, 1, session_id, now_fn=lambda: NOW)
    second = establish_session(db, 1, session_id, now_fn=lambda: NOW)

    assert first.outcome is SessionOwnershipOutcome.CLAIMED
    assert second.outcome is SessionOwnershipOutcome.REENTERED
    assert second.owner_hash_persisted is False


def test_a_repeated_request_from_the_same_browser_is_idempotent(db):
    seed_attempt(db)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    before = attempt_row(db).active_session_id_hash

    for _ in range(3):
        claim = establish_session(db, 1, session_id, now_fn=lambda: NOW)
        assert claim.owner_hash_persisted is False

    assert attempt_row(db).active_session_id_hash == before


def test_a_retry_does_not_record_a_blocked_event(db):
    seed_attempt(db)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED not in event_types(db)


def test_the_handoff_does_not_reset_the_attempt_clock_or_position(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    before = attempt_row(db)
    started_at, deadline_at, position = (
        before.started_at,
        before.deadline_at,
        before.current_question_position,
    )
    session_id = uuid.uuid4()

    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    after = attempt_row(db)
    assert after.started_at == started_at
    assert after.deadline_at == deadline_at
    assert after.current_question_position == position


# ---------------------------------------------------------------------------
# A second browser is refused and recorded
# ---------------------------------------------------------------------------


def test_a_different_session_id_cannot_take_over(db):
    seed_attempt(db)
    owner = uuid.uuid4()
    establish_session(db, 1, owner, now_fn=lambda: NOW)
    before = attempt_row(db).active_session_id_hash

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash == before


def test_a_blocked_takeover_is_recorded_as_a_concurrent_session_event(db):
    seed_attempt(db)
    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED in event_types(db)


def test_the_blocked_event_carries_no_ownership_material(db):
    seed_attempt(db)
    owner = uuid.uuid4()
    establish_session(db, 1, owner, now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    blocked = [
        row
        for row in events(db)
        if row.event_type is AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]
    assert blocked
    for row in blocked:
        assert row.event_metadata == {}
        assert str(owner) not in str(row.event_metadata)


def test_the_blocked_event_uses_the_server_clock(db):
    seed_attempt(db)
    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    blocked = next(
        row
        for row in events(db)
        if row.event_type is AttemptEventType.CONCURRENT_SESSION_BLOCKED
    )
    assert blocked.occurred_at.replace(tzinfo=NOW.tzinfo) == NOW


@pytest.mark.parametrize("presented", [None, "not-a-uuid", "", 123])
def test_an_unusable_session_id_is_refused_once_the_attempt_is_owned(db, presented):
    seed_attempt(db)
    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, presented, now_fn=lambda: NOW)


def test_a_corrupt_persisted_hash_fails_closed(db):
    seed_attempt(db)
    row = attempt_row(db)
    row.active_session_id_hash = "not-a-real-hash"
    db.commit()

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)


def test_the_owner_is_never_replaced_by_a_later_request(db):
    seed_attempt(db)
    owner = uuid.uuid4()
    establish_session(db, 1, owner, now_fn=lambda: NOW)

    for _ in range(3):
        with pytest.raises(SessionClaimedError):
            establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert session_id_matches_hash(
        owner, attempt_row(db).active_session_id_hash
    ) is True


# ---------------------------------------------------------------------------
# Re-entry: eligible, idempotent, and recorded exactly once
# ---------------------------------------------------------------------------


def test_the_owning_browser_can_re_enter(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    claim = reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.REENTERED
    assert claim.owner_hash_persisted is False


def test_a_successful_re_entry_records_the_reentered_event(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert AttemptEventType.REENTERED in event_types(db)


def test_a_retry_does_not_duplicate_the_reentered_event(db):
    """Issue #144: repeated requests must not create duplicate re-entry events."""

    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    for _ in range(5):
        reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert event_types(db).count(AttemptEventType.REENTERED) == 1


def test_a_second_source_request_does_not_record_reentered(db):
    """The webcam and screen requests are one session, not two re-entries."""

    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()

    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    assert AttemptEventType.REENTERED not in event_types(db)


def test_the_initial_claim_does_not_record_reentered(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)

    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert AttemptEventType.REENTERED not in event_types(db)


def test_re_entry_does_not_reset_the_clock_or_the_position(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    before = attempt_row(db)
    started_at, deadline_at, position = (
        before.started_at,
        before.deadline_at,
        before.current_question_position,
    )
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    after = attempt_row(db)
    assert after.started_at == started_at
    assert after.deadline_at == deadline_at
    assert after.current_question_position == position


def test_re_entry_does_not_write_a_new_owner_hash(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    before = attempt_row(db).active_session_id_hash

    reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash == before


def test_a_different_session_id_is_refused_on_re_entry(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        reenter_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED in event_types(db)


def test_a_refused_re_entry_does_not_record_reentered(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    with pytest.raises(SessionClaimedError):
        reenter_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert AttemptEventType.REENTERED not in event_types(db)


def test_re_entry_never_adopts_an_unowned_attempt(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)

    with pytest.raises(SessionIdRejectedError):
        reenter_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash is None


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
def test_every_non_in_progress_status_is_refused_on_re_entry(db, status):
    seed_attempt(db, status=status)
    session_id = uuid.uuid4()
    if status is not AttemptStatus.NOT_STARTED:
        # Give it an owner so the refusal is about status, not ownership.
        attempt_row(db).active_session_id_hash = hash_session_id(session_id)
        db.commit()

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, 1, session_id, now_fn=lambda: NOW)


def test_an_expired_deadline_is_refused_on_re_entry(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS, deadline_at=NOW - DAY)
    session_id = uuid.uuid4()
    attempt_row(db).active_session_id_hash = hash_session_id(session_id)
    db.commit()

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, 1, session_id, now_fn=lambda: NOW)


def test_exactly_the_deadline_instant_is_refused(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS, deadline_at=NOW)
    session_id = uuid.uuid4()
    attempt_row(db).active_session_id_hash = hash_session_id(session_id)
    db.commit()

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, 1, session_id, now_fn=lambda: NOW)


def test_a_missing_attempt_is_refused_on_re_entry(db):
    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, 999, uuid.uuid4(), now_fn=lambda: NOW)


def test_a_closed_invitation_window_does_not_block_re_entry(db):
    """The attempt's own deadline is authoritative, not the invitation window."""

    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    invitation = db.scalar(select(ExamInvitation).where(ExamInvitation.id == 1))
    invitation.expires_at = NOW - DAY
    db.commit()
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)

    claim = reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.REENTERED


def test_a_corrupt_hash_fails_closed_on_re_entry(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    attempt_row(db).active_session_id_hash = "not-a-real-hash"
    db.commit()

    with pytest.raises(SessionClaimedError):
        reenter_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)


# ---------------------------------------------------------------------------
# Release
# ---------------------------------------------------------------------------


def test_release_clears_the_owner_hash(db):
    seed_attempt(db)
    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    outcome = release_session(db, 1, now_fn=lambda: NOW)

    assert outcome is SessionOwnershipOutcome.RELEASED
    assert attempt_row(db).active_session_id_hash is None


def test_release_of_an_unowned_attempt_is_a_no_op(db):
    seed_attempt(db)

    outcome = release_session(db, 1, now_fn=lambda: NOW)

    assert outcome is SessionOwnershipOutcome.ALREADY_RELEASED


def test_release_of_a_missing_attempt_is_refused(db):
    with pytest.raises(AttemptNotEligibleForSessionError):
        release_session(db, 999, now_fn=lambda: NOW)


def test_a_refused_re_entry_does_not_clear_the_owner_hash(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    before = attempt_row(db).active_session_id_hash

    with pytest.raises(SessionClaimedError):
        reenter_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert attempt_row(db).active_session_id_hash == before


def test_a_released_attempt_can_be_claimed_by_a_new_browser(db):
    seed_attempt(db)
    establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)
    release_session(db, 1, now_fn=lambda: NOW)
    new_session = uuid.uuid4()

    claim = establish_session(db, 1, new_session, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert session_id_matches_hash(
        new_session, attempt_row(db).active_session_id_hash
    ) is True


# ---------------------------------------------------------------------------
# No leakage
# ---------------------------------------------------------------------------


def test_no_event_metadata_carries_ownership_material(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    reenter_session(db, 1, session_id, now_fn=lambda: NOW)
    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, uuid.uuid4(), now_fn=lambda: NOW)

    assert events(db)
    for row in events(db):
        assert row.event_metadata == {}


def test_the_service_never_logs_ownership_material(db, caplog):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    session_id = uuid.uuid4()
    caplog.set_level(logging.DEBUG)

    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    reenter_session(db, 1, session_id, now_fn=lambda: NOW)

    assert str(session_id) not in caplog.text
    assert hash_session_id(session_id) not in caplog.text


def test_the_service_takes_no_transaction_ownership(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    calls = []

    @event.listens_for(db, "before_commit")
    def before_commit(_session):
        calls.append("commit")

    @event.listens_for(db, "after_rollback")
    def after_rollback(_session):
        calls.append("rollback")

    session_id = uuid.uuid4()
    establish_session(db, 1, session_id, now_fn=lambda: NOW)
    reenter_session(db, 1, session_id, now_fn=lambda: NOW)
    release_session(db, 1, now_fn=lambda: NOW)

    assert calls == []


def test_the_service_exposes_no_capability_machinery():
    """The parallel capability credential is gone; ``session_id`` is the key."""

    for name in dir(candidate_reentry):
        assert "capability" not in name.lower()


def test_the_event_types_are_the_existing_ones():
    assert AttemptEventType.REENTERED.value == "Reentered"
    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED.value == "ConcurrentSessionBlocked"


def test_live_lease_blocks_a_second_browser_and_expired_lease_fences_old_owner(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    owner = uuid.uuid4()
    contender = uuid.uuid4()
    attempt = attempt_row(db)
    original_deadline = attempt.deadline_at
    establish_session(db, 1, owner, now_fn=lambda: NOW)
    db.commit()

    with pytest.raises(SessionClaimedError):
        establish_session(db, 1, contender, now_fn=lambda: NOW + __import__("datetime").timedelta(seconds=30))
    db.rollback()

    claim = establish_session(db, 1, contender, now_fn=lambda: NOW + __import__("datetime").timedelta(seconds=46))
    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert attempt_row(db).session_generation == 2
    assert attempt_row(db).deadline_at == original_deadline
    assert session_id_matches_hash(contender, attempt_row(db).active_session_id_hash)
    with pytest.raises(SessionClaimedError):
        candidate_reentry.require_active_session(db, 1, owner, 1)


def test_heartbeat_extends_only_the_lease(db):
    seed_attempt(db, status=AttemptStatus.IN_PROGRESS)
    owner = uuid.uuid4()
    establish_session(db, 1, owner, now_fn=lambda: NOW)
    attempt = attempt_row(db)
    deadline = attempt.deadline_at

    lease = heartbeat_session(db, 1, owner, 1, now_fn=lambda: NOW + __import__("datetime").timedelta(seconds=10))

    assert lease == NOW + __import__("datetime").timedelta(seconds=10 + candidate_reentry.SESSION_LEASE_SECONDS)
    assert attempt_row(db).deadline_at == deadline
