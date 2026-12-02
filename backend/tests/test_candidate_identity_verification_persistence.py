"""Issue #96 tests: persisting successful identity verification state.

The field under test is ``ExamInvitation.identity_verified_at``. These tests
drive the real service and the real endpoint, so they cover the wiring rather
than a helper: the timestamp must be written by the backend, from the server
clock, only on a successful match, only once, and it must survive commits, new
sessions, and rollbacks.

PRD rules under test: FR-11 and FR-12 (page 7), FR-15 (page 7), section 5.2
(page 4), section 9 (page 12), section 11.3 items 3 and 4 (page 13), FR-16
(page 8).

Migration behaviour is covered in ``test_identity_verified_at_migration.py``,
which needs real PostgreSQL for the upgrade/downgrade cycle.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.main import app
from app.models import (
    AssessmentAttempt,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.schemas.candidate_identity_verification import (
    CandidateIdentityVerificationRequest,
)
from app.services import candidate_identity_lockout as lockout
from app.services import invitation_validation as validation
from app.services.candidate_identity_lockout import (
    IDENTITY_LOCKOUT_DURATION_SECONDS,
    verify_candidate_identity_with_lockout,
)
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

ENDPOINT = "/api/v1/candidates/identity-verification"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _make_engine(url: str = "sqlite://"):
    engine = create_engine(
        url,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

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
    return engine


@pytest.fixture
def engine():
    engine = _make_engine()
    yield engine
    engine.dispose()


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session


@pytest.fixture
def clock(monkeypatch):
    """A controllable server clock shared by the validation and lockout services."""

    state = {"now": NOW}

    def now() -> datetime:
        return state["now"]

    monkeypatch.setattr(validation, "_utc_now", now)
    monkeypatch.setattr(lockout, "_utc_now", now)
    return state


@pytest.fixture
def client(db, clock, monkeypatch):
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def seed(db: Session, *, email="sara@example.com", phone="+989121234567"):
    hr = HRUser(
        id=1, username="hr", password_hash="hash",
        first_name="Test", last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        id=1,
        name="Backend Exam",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()
    candidate = Candidate(
        id=1, first_name="Sara", last_name="Ahmadi", email=email, phone=phone
    )
    db.add(candidate)
    db.flush()
    raw = generate_invitation_token()
    invitation = ExamInvitation(
        id=1,
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw),
        status=InvitationStatus.PENDING,
        created_at=NOW - 2 * DAY,
        expires_at=NOW + DAY,
    )
    db.add(invitation)
    db.flush()
    db.commit()
    return exam, candidate, invitation, raw


def request_for(raw: str, **overrides) -> CandidateIdentityVerificationRequest:
    data = {"token": raw, "email": "sara@example.com", "phone": "+989121234567"}
    data.update(overrides)
    return CandidateIdentityVerificationRequest(**data)


def reload(db: Session, invitation_id: int = 1) -> ExamInvitation:
    db.expire_all()
    invitation = db.get(ExamInvitation, invitation_id)
    assert invitation is not None
    return invitation


def as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 1. A successful verification records the timestamp
# ---------------------------------------------------------------------------


def test_successful_verification_sets_the_timestamp(db, clock):
    exam, candidate, invitation, raw = seed(db)
    assert reload(db).identity_verified_at is None

    result = verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.commit()

    assert result.verified is True
    assert as_utc(reload(db).identity_verified_at) == NOW


def test_successful_verification_through_the_endpoint_sets_the_timestamp(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "sara@example.com",
            "phone": "+989121234567",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "Verified"}
    assert as_utc(reload(db).identity_verified_at) == NOW


def test_timestamp_uses_the_server_clock_not_the_request(client, db, clock):
    """The client supplies no timestamp; the server's clock decides the value."""

    exam, candidate, invitation, raw = seed(db)
    later = NOW + timedelta(hours=3)
    clock["now"] = later

    client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "sara@example.com",
            "phone": "+989121234567",
        },
    )

    assert as_utc(reload(db).identity_verified_at) == later


def test_client_supplied_verification_fields_are_rejected(client, db):
    """No frontend flag or timestamp is accepted; the contract forbids extras."""

    exam, candidate, invitation, raw = seed(db)

    for extra in (
        {"identity_verified_at": "2026-06-15T12:00:00Z"},
        {"identity_verified": True},
        {"verified_at": "2026-06-15T12:00:00Z"},
    ):
        response = client.post(
            ENDPOINT,
            json={
                "token": raw,
                "email": "sara@example.com",
                "phone": "+989121234567",
                **extra,
            },
        )
        assert response.status_code == 422
        assert raw not in response.text

    assert reload(db).identity_verified_at is None


# ---------------------------------------------------------------------------
# 2. Persistence across commits, sessions, and application restarts
# ---------------------------------------------------------------------------


def test_timestamp_is_readable_in_a_fresh_session(engine, db, clock):
    exam, candidate, invitation, raw = seed(db)
    verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.commit()

    with Session(engine) as fresh:
        persisted = fresh.get(ExamInvitation, invitation.id)
        assert persisted is not None
        assert as_utc(persisted.identity_verified_at) == NOW


def test_timestamp_survives_an_application_restart(tmp_path, clock):
    """A new engine over the same database file sees the same recorded timestamp.

    A restart is modelled as a brand-new engine and session factory against the
    same on-disk database: nothing in the process's memory carries the value, so
    it can only come from the row. A file is required here because a second
    engine over ``sqlite://`` would open a different in-memory database.
    """

    path = tmp_path / "restart.db"
    first = _make_engine(f"sqlite:///{path.as_posix()}")
    try:
        with Session(first) as session:
            exam, candidate, invitation, raw = seed(session)
            verify_candidate_identity_with_lockout(
                session, request_for(raw), now_fn=lambda: clock["now"]
            )
            session.commit()
            invitation_id = invitation.id
    finally:
        first.dispose()

    restarted = create_engine(f"sqlite:///{path.as_posix()}")
    try:
        with Session(restarted) as session:
            persisted = session.get(ExamInvitation, invitation_id)
            assert persisted is not None
            assert as_utc(persisted.identity_verified_at) == NOW
    finally:
        restarted.dispose()


def test_timestamp_is_stored_as_timezone_aware(db, clock):
    exam, candidate, invitation, raw = seed(db)
    verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.commit()

    column = ExamInvitation.__table__.c.identity_verified_at
    assert column.type.timezone is True
    assert column.nullable is True


# ---------------------------------------------------------------------------
# 3. The first success wins
# ---------------------------------------------------------------------------


def test_repeated_success_does_not_overwrite_the_original_timestamp(
    client, db, clock
):
    """The field records the first verification, not the most recent one."""

    exam, candidate, invitation, raw = seed(db)
    body = {
        "token": raw,
        "email": "sara@example.com",
        "phone": "+989121234567",
    }

    client.post(ENDPOINT, json=body)
    first = as_utc(reload(db).identity_verified_at)

    clock["now"] = NOW + timedelta(minutes=30)
    client.post(ENDPOINT, json=body)
    second = as_utc(reload(db).identity_verified_at)

    assert first == NOW
    assert second == NOW


def test_repeated_success_after_failures_keeps_the_original_timestamp(
    client, db, clock
):
    exam, candidate, invitation, raw = seed(db)
    good = {"token": raw, "email": "sara@example.com", "phone": "+989121234567"}
    bad = {"token": raw, "email": "wrong@example.com", "phone": "+989351112233"}

    client.post(ENDPOINT, json=good)
    original = as_utc(reload(db).identity_verified_at)

    clock["now"] = NOW + timedelta(minutes=5)
    client.post(ENDPOINT, json=bad)
    clock["now"] = NOW + timedelta(minutes=10)
    client.post(ENDPOINT, json=good)

    assert as_utc(reload(db).identity_verified_at) == original == NOW


# ---------------------------------------------------------------------------
# 4. Failure never touches the timestamp
# ---------------------------------------------------------------------------


def test_failed_verification_does_not_set_the_timestamp(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "wrong@example.com",
            "phone": "+989351112233",
        },
    )

    assert response.json() == {"outcome": "Mismatch"}
    assert reload(db).identity_verified_at is None


def test_failed_verification_after_success_does_not_clear_the_timestamp(
    client, db, clock
):
    exam, candidate, invitation, raw = seed(db)
    good = {"token": raw, "email": "sara@example.com", "phone": "+989121234567"}
    bad = {"token": raw, "email": "wrong@example.com", "phone": "+989351112233"}

    client.post(ENDPOINT, json=good)
    recorded = as_utc(reload(db).identity_verified_at)

    clock["now"] = NOW + timedelta(minutes=2)
    client.post(ENDPOINT, json=bad)

    assert as_utc(reload(db).identity_verified_at) == recorded == NOW


def test_lockout_after_success_does_not_erase_the_timestamp(client, db, clock):
    """A later lockout is lockout state; the verification record survives it."""

    exam, candidate, invitation, raw = seed(db)
    good = {"token": raw, "email": "sara@example.com", "phone": "+989121234567"}
    bad = {"token": raw, "email": "wrong@example.com", "phone": "+989351112233"}

    client.post(ENDPOINT, json=good)
    recorded = as_utc(reload(db).identity_verified_at)

    for _ in range(5):
        client.post(ENDPOINT, json=bad)

    persisted = reload(db)
    assert persisted.failed_identity_attempts == 5
    assert persisted.identity_locked_until is not None
    assert as_utc(persisted.identity_verified_at) == recorded == NOW


def test_unusable_invitation_does_not_set_the_timestamp(db, clock):
    exam, candidate, invitation, raw = seed(db)
    invitation.expires_at = NOW - timedelta(hours=1)
    db.commit()

    result = verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.commit()

    assert result.identity_checked is False
    assert reload(db).identity_verified_at is None


def test_unknown_token_does_not_set_any_timestamp(db, clock):
    exam, candidate, invitation, raw = seed(db)

    verify_candidate_identity_with_lockout(
        db,
        request_for(generate_invitation_token()),
        now_fn=lambda: clock["now"],
    )
    db.commit()

    assert reload(db).identity_verified_at is None


def test_invalid_input_does_not_set_the_timestamp(db, clock):
    exam, candidate, invitation, raw = seed(db)

    from app.schemas.candidate_identity_verification import (
        CandidateIdentityInputError,
    )

    with pytest.raises(CandidateIdentityInputError):
        verify_candidate_identity_with_lockout(
            db,
            CandidateIdentityVerificationRequest(token=raw, email=None, phone=None),
            now_fn=lambda: clock["now"],
        )

    assert reload(db).identity_verified_at is None


# ---------------------------------------------------------------------------
# 5. Lockout behaviour is unchanged
# ---------------------------------------------------------------------------


def test_failure_counter_and_lockout_are_unchanged(db, clock):
    exam, candidate, invitation, raw = seed(db)

    for expected in range(1, 5):
        result = verify_candidate_identity_with_lockout(
            db, request_for(raw, email="wrong@example.com"), now_fn=lambda: clock["now"]
        )
        db.commit()
        assert result.failed_attempts == expected
        assert reload(db).identity_locked_until is None

    result = verify_candidate_identity_with_lockout(
        db, request_for(raw, email="wrong@example.com"), now_fn=lambda: clock["now"]
    )
    db.commit()

    persisted = reload(db)
    assert result.failed_attempts == 5
    assert persisted.failed_identity_attempts == 5
    assert as_utc(persisted.identity_locked_until) == NOW + timedelta(
        seconds=IDENTITY_LOCKOUT_DURATION_SECONDS
    )
    assert persisted.identity_verified_at is None


def test_success_still_resets_the_counter_and_lock(db, clock):
    exam, candidate, invitation, raw = seed(db)
    for _ in range(4):
        verify_candidate_identity_with_lockout(
            db, request_for(raw, email="wrong@example.com"), now_fn=lambda: clock["now"]
        )
    db.commit()

    verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.commit()

    persisted = reload(db)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None
    assert as_utc(persisted.identity_verified_at) == NOW


def test_active_lockout_still_rejects_correct_credentials(db, clock):
    exam, candidate, invitation, raw = seed(db)
    for _ in range(5):
        verify_candidate_identity_with_lockout(
            db, request_for(raw, email="wrong@example.com"), now_fn=lambda: clock["now"]
        )
    db.commit()

    result = verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"] + timedelta(minutes=1)
    )
    db.commit()

    assert result.is_locked is True
    assert result.verified is False
    assert reload(db).identity_verified_at is None


def test_verification_creates_no_attempt_and_keeps_invitation_pending(client, db):
    exam, candidate, invitation, raw = seed(db)

    client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "sara@example.com",
            "phone": "+989121234567",
        },
    )

    assert db.scalars(select(AssessmentAttempt)).all() == []
    assert reload(db).status is InvitationStatus.PENDING


# ---------------------------------------------------------------------------
# 6. Transaction boundary
# ---------------------------------------------------------------------------


def test_rollback_discards_the_timestamp(engine, db, clock):
    """A rolled-back verification leaves no timestamp behind."""

    exam, candidate, invitation, raw = seed(db)

    verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )
    db.rollback()

    with Session(engine) as fresh:
        assert fresh.get(ExamInvitation, invitation.id).identity_verified_at is None


def test_failed_commit_leaves_no_partial_state(engine, db, clock, monkeypatch):
    """A commit failure must not persist the timestamp or the counter reset."""

    exam, candidate, invitation, raw = seed(db)
    for _ in range(3):
        verify_candidate_identity_with_lockout(
            db, request_for(raw, email="wrong@example.com"), now_fn=lambda: clock["now"]
        )
    db.commit()
    assert reload(db).failed_identity_attempts == 3

    verify_candidate_identity_with_lockout(
        db, request_for(raw), now_fn=lambda: clock["now"]
    )

    def explode(*args, **kwargs):
        raise RuntimeError("simulated commit failure")

    monkeypatch.setattr(db, "commit", explode)
    with pytest.raises(RuntimeError):
        db.commit()
    db.rollback()
    monkeypatch.undo()

    with Session(engine) as fresh:
        persisted = fresh.get(ExamInvitation, invitation.id)
        assert persisted.identity_verified_at is None
        assert persisted.failed_identity_attempts == 3


def test_timestamp_and_counter_change_are_one_unit_of_work(client, db, clock):
    """The success path writes the reset and the timestamp in the same commit."""

    exam, candidate, invitation, raw = seed(db)
    for _ in range(4):
        client.post(
            ENDPOINT,
            json={
                "token": raw,
                "email": "wrong@example.com",
                "phone": "+989351112233",
            },
        )
    assert reload(db).failed_identity_attempts == 4

    client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "sara@example.com",
            "phone": "+989121234567",
        },
    )

    persisted = reload(db)
    assert persisted.failed_identity_attempts == 0
    assert as_utc(persisted.identity_verified_at) == NOW


# ---------------------------------------------------------------------------
# 7. The response still says nothing about verification state
# ---------------------------------------------------------------------------


def test_response_does_not_expose_the_verification_timestamp(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = client.post(
        ENDPOINT,
        json={
            "token": raw,
            "email": "sara@example.com",
            "phone": "+989121234567",
        },
    )

    assert set(response.json()) == {"outcome"}
    body = response.text.lower()
    for marker in ("identity_verified_at", "verified_at", "2026-06-15", "timestamp"):
        assert marker not in body
