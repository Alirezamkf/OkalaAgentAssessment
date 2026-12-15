"""PostgreSQL-only session ownership concurrency tests.

Set ``CANDIDATE_SESSION_TEST_POSTGRES_URL`` to a disposable database whose name
contains ``test``. Each test uses a unique schema and drops only that schema.
SQLite is deliberately not used here because it does not implement row locks.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AttemptEvent,
    AttemptEventType,
    AttemptSessionRevocation,
    AttemptStatus,
    Candidate,
    Exam,
    ExamInvitation,
    ExamStatus,
    InvitationStatus,
    User,
)
from app.services.candidate_reentry import (
    SessionClaimedError,
    SessionOwnershipOutcome,
    hash_session_id,
    reenter_session,
    require_active_session,
)

PG_URL_ENV = "CANDIDATE_SESSION_TEST_POSTGRES_URL"
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def _test_database_url() -> str:
    raw = os.environ.get(PG_URL_ENV)
    if not raw:
        pytest.skip(f"{PG_URL_ENV} is not set; PostgreSQL session tests were not run")
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = (make_url(raw).database or "").lower()
    if "test" not in database:
        pytest.skip(
            f"{PG_URL_ENV} database name must contain 'test'; refusing to connect"
        )
    return raw


@pytest.fixture
def postgres_engine():
    url = _test_database_url()
    schema = f"session_ownership_test_{uuid4().hex}"
    admin_engine = create_engine(url, pool_pre_ping=True)
    try:
        with admin_engine.begin() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    except Exception as error:
        admin_engine.dispose()
        pytest.fail(f"Could not create isolated PostgreSQL test schema: {type(error).__name__}")

    engine = create_engine(
        url,
        pool_size=12,
        max_overflow=0,
        pool_pre_ping=True,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with admin_engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        admin_engine.dispose()


def _seed_owned_attempt(engine, owner, *, lease_expired: bool) -> None:
    lease = NOW - timedelta(seconds=1) if lease_expired else NOW + timedelta(seconds=45)
    with Session(engine) as db:
        hr = User(
            username="session-test-hr",
            password_hash="hash",
            first_name="Test",
            last_name="HR",
            position="Recruiter",
        )
        db.add(hr)
        db.flush()
        exam = Exam(
            name="Session ownership test",
            status=ExamStatus.PUBLISHED,
            duration_minutes=25,
            available_from=NOW - timedelta(days=1),
            available_until=NOW + timedelta(days=1),
            created_by_hr_user_id=hr.id,
        )
        candidate = Candidate(
            first_name="Test",
            last_name="Candidate",
            email="session-test@example.invalid",
            phone="+989120000000",
        )
        db.add_all([exam, candidate])
        db.flush()
        invitation = ExamInvitation(
            candidate_id=candidate.id,
            exam_id=exam.id,
            token_hash="a" * 64,
            status=InvitationStatus.PENDING,
            created_at=NOW - timedelta(days=1),
            expires_at=NOW + timedelta(days=1),
            identity_verified_at=NOW - timedelta(days=1),
        )
        db.add(invitation)
        db.flush()
        db.add(
            AssessmentAttempt(
                exam_id=exam.id,
                candidate_id=candidate.id,
                exam_invitation_id=invitation.id,
                status=AttemptStatus.IN_PROGRESS,
                started_at=NOW - timedelta(minutes=5),
                deadline_at=NOW + timedelta(minutes=20),
                current_question_position=1,
                active_session_id_hash=hash_session_id(owner),
                session_generation=1,
                session_lease_expires_at=lease,
            )
        )
        db.commit()


def _attempt(engine) -> AssessmentAttempt:
    with Session(engine) as db:
        return db.scalars(select(AssessmentAttempt)).one()


def test_postgres_active_lease_blocks_second_browser(postgres_engine):
    owner = uuid4()
    competitor = uuid4()
    _seed_owned_attempt(postgres_engine, owner, lease_expired=False)

    with Session(postgres_engine) as db:
        with pytest.raises(SessionClaimedError):
            reenter_session(db, 1, competitor, generation=1, now_fn=lambda: NOW)
        db.commit()  # Preserve the expected ConcurrentSessionBlocked event.

    attempt = _attempt(postgres_engine)
    assert attempt.active_session_id_hash == hash_session_id(owner)
    assert attempt.session_generation == 1
    assert attempt.status is AttemptStatus.IN_PROGRESS


def test_postgres_expired_lease_has_one_concurrent_reentry_winner(postgres_engine, monkeypatch):
    owner = uuid4()
    replacements = [uuid4() for _ in range(8)]
    _seed_owned_attempt(postgres_engine, owner, lease_expired=True)
    from threading import Barrier

    barrier = Barrier(len(replacements))

    def claim(session_id):
        with Session(postgres_engine) as db:
            barrier.wait(timeout=10)
            try:
                result = reenter_session(
                    db, 1, session_id, generation=1, now_fn=lambda: NOW
                )
                db.commit()
                return result.outcome, session_id
            except SessionClaimedError:
                db.commit()  # Keep the blocked-session audit event.
                return None, session_id

    with ThreadPoolExecutor(max_workers=len(replacements)) as pool:
        results = list(pool.map(claim, replacements))

    winners = [session_id for outcome, session_id in results if outcome is SessionOwnershipOutcome.CLAIMED]
    assert len(winners) == 1
    winner = winners[0]
    monkeypatch.setattr("app.services.candidate_reentry._utc_now", lambda: NOW)

    attempt = _attempt(postgres_engine)
    assert attempt.active_session_id_hash == hash_session_id(winner)
    assert attempt.session_generation == 2
    assert attempt.status is AttemptStatus.IN_PROGRESS
    with Session(postgres_engine) as db:
        revocation = db.scalars(
            select(AttemptSessionRevocation).where(
                AttemptSessionRevocation.attempt_id == attempt.id,
                AttemptSessionRevocation.session_id_hash == hash_session_id(owner),
            )
        ).one()
        reentered_events = db.scalars(
            select(AttemptEvent).where(
                AttemptEvent.attempt_id == attempt.id,
                AttemptEvent.event_type == AttemptEventType.REENTERED,
            )
        ).all()
        blocked_events = db.scalars(
            select(AttemptEvent).where(
                AttemptEvent.attempt_id == attempt.id,
                AttemptEvent.event_type == AttemptEventType.CONCURRENT_SESSION_BLOCKED,
            )
        ).all()
    assert len(reentered_events) == 1
    assert len(blocked_events) == len(replacements) - 1
    assert revocation.generation == 1

    with Session(postgres_engine) as db:
        require_active_session(db, attempt.id, winner, 2)

    # The displaced browser's original credentials cannot authorize mutations.
    with Session(postgres_engine) as db:
        with pytest.raises(SessionClaimedError):
            require_active_session(db, attempt.id, owner, 1)

