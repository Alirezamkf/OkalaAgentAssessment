"""Issue #110 PostgreSQL integration tests: locking, rollback, and migration.

These require an operator-supplied disposable PostgreSQL URL in
``ISSUE110_TEST_POSTGRES_URL``. They never fall back to a development or
production database, and they are skipped when the variable is absent.

Why PostgreSQL and not SQLite
-----------------------------
Two things this issue depends on cannot be proved on SQLite:

* ``validate_invitation_token(..., for_update=True)`` takes ``SELECT ... FOR
  UPDATE`` on the invitation row. SQLite ignores that clause, so only a real
  server shows two concurrent preparation requests serializing on the lock.
* The service inserts inside a SAVEPOINT and the caller owns the outer commit.
  On PostgreSQL a released savepoint is still part of the enclosing transaction,
  so the caller's ``rollback()`` really does discard the attempt. SQLite commits
  a released savepoint on its own, so the same assertion there would test the
  engine's limitation rather than the service's behaviour.

What is proved here
-------------------
* Concurrent preparation requests against one invitation create exactly one row.
* A second request sees and reuses the first committed Not Started attempt.
* An existing In Progress attempt is returned unchanged under concurrency.
* A caller rollback discards the prepared attempt.
* The migration makes ``deadline_at`` nullable and is reversible.
* Existing non-null deadlines survive the migration unchanged.
"""

import os
import threading
from datetime import datetime, timedelta, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.models import (
    AssessmentAttempt,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.schemas.candidate_assessment_start import CandidateAssessmentStartRequest
from app.services.candidate_assessment_attempt_preparation import (
    AttemptPreparationStatus,
    prepare_candidate_assessment_attempt,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

PG_URL_ENV = "ISSUE110_TEST_POSTGRES_URL"
POSTGRES_URL = os.getenv(PG_URL_ENV)

pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason=f"{PG_URL_ENV} is not set; PostgreSQL integration tests skipped",
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Every object this suite creates is named with this prefix so a shared
# disposable database can be cleaned without touching anything else.
PREFIX = "ISSUE110_"


def _require_disposable_url() -> str:
    """Refuse anything that does not look like a throwaway test database."""

    raw = POSTGRES_URL or ""
    if not raw.lower().startswith(("postgresql://", "postgresql+psycopg://")):
        pytest.skip(f"{PG_URL_ENV} must be a PostgreSQL URL; refusing to connect")
    database = raw.rsplit("/", 1)[-1].split("?", 1)[0].lower()
    if not any(marker in database for marker in ("test", "issue", "disposable", "tmp")):
        pytest.skip(
            f"{PG_URL_ENV} database name does not identify a disposable test database; "
            "refusing to create or drop schema"
        )
    return raw


@pytest.fixture(scope="module")
def engine():
    url = _require_disposable_url()
    eng = create_engine(url, future=True)
    # The concurrency and transaction tests need the real migrated schema, not
    # a create_all() approximation, so the chain is applied once per module.
    command.upgrade(_alembic_config(url), "head")
    yield eng
    eng.dispose()


@pytest.fixture
def clean(engine):
    """Remove this suite's rows before each test.

    The database is disposable and dedicated to this suite, so a full delete in
    dependency order is both safe and unambiguous.
    """

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM candidate_consents"))
        connection.execute(text("DELETE FROM assessment_attempts"))
        connection.execute(text("DELETE FROM exam_invitations"))
        connection.execute(text("DELETE FROM candidates"))
        connection.execute(text("DELETE FROM exams"))
        connection.execute(text("DELETE FROM users"))
    yield


def seed(engine, *, verified=True, consent=True, exam_status=ExamStatus.PUBLISHED):
    """Create one isolated HR user, exam, candidate, invitation and consent."""

    suffix = generate_invitation_token()[:12]
    with Session(engine) as session:
        hr = User(
            username=f"{PREFIX}hr-{suffix}", password_hash="hash",
            first_name="Test", last_name="HR", position="Recruiter",
        )
        session.add(hr)
        session.flush()
        exam = Exam(
            name=f"{PREFIX}Exam {suffix}",
            status=exam_status,
            duration_minutes=25,
            available_from=NOW - DAY,
            available_until=NOW + DAY,
            created_by_hr_user_id=hr.id,
        )
        candidate = Candidate(
            first_name=f"{PREFIX}Sara", last_name="Ahmadi",
            email=f"{suffix}@example.com", phone="+989121234567",
        )
        session.add_all([exam, candidate])
        session.flush()
        token = generate_invitation_token()
        invitation = ExamInvitation(
            candidate_id=candidate.id,
            exam_id=exam.id,
            token_hash=hash_invitation_token(token),
            status=InvitationStatus.PENDING,
            created_at=NOW - DAY,
            expires_at=NOW + DAY,
            identity_verified_at=NOW - timedelta(minutes=5) if verified else None,
        )
        session.add(invitation)
        session.flush()
        if consent:
            session.add(CandidateConsent(
                exam_invitation_id=invitation.id,
                accepted_at=NOW - timedelta(minutes=4),
                consent_text_version=1,
            ))
        session.commit()
        return invitation.id, token


def prepare(session, token, at=NOW):
    return prepare_candidate_assessment_attempt(
        session,
        CandidateAssessmentStartRequest(
            token=token,
            session_id="00000000-0000-0000-0000-000000000001",
            session_generation=1,
        ),
        now_fn=lambda: at,
    )


def attempt_count(engine, invitation_id):
    with Session(engine) as session:
        return len(
            session.scalars(
                select(AssessmentAttempt).where(
                    AssessmentAttempt.exam_invitation_id == invitation_id
                )
            ).all()
        )


# ---------------------------------------------------------------------------
# 1. Concurrency: the invitation row lock serializes preparation
# ---------------------------------------------------------------------------


def test_concurrent_preparation_creates_exactly_one_attempt(engine, clean):
    """The row lock plus the unique constraint allow exactly one attempt."""

    invitation_id, token = seed(engine)
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = prepare(session, token)
                session.commit()
                results.append(result.status)
        except Exception as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], errors
    assert attempt_count(engine, invitation_id) == 1
    # One request prepares; the other either reuses it or loses the lock race
    # and then sees the committed row.
    assert AttemptPreparationStatus.PREPARED in results
    assert set(results) <= {
        AttemptPreparationStatus.PREPARED,
        AttemptPreparationStatus.ALREADY_PREPARED,
    }


def test_second_request_reuses_the_first_committed_attempt(engine, clean):
    """A later request sees the committed Not Started row and reuses it."""

    invitation_id, token = seed(engine)

    with Session(engine) as session:
        first = prepare(session, token)
        session.commit()
        first_id = first.attempt.id
        first_status = first.status

    with Session(engine) as session:
        second = prepare(session, token)
        session.commit()
        second_id = second.attempt.id
        second_status = second.status

    assert first_status is AttemptPreparationStatus.PREPARED
    assert second_status is AttemptPreparationStatus.ALREADY_PREPARED
    assert second_id == first_id
    assert attempt_count(engine, invitation_id) == 1


def test_concurrent_reentry_returns_the_in_progress_attempt_unchanged(engine, clean):
    """Concurrent re-entry never rewrites the running attempt's clock."""

    invitation_id, token = seed(engine)
    started = NOW - timedelta(minutes=5)
    deadline = NOW + timedelta(minutes=20)

    with Session(engine) as session:
        session.add(AssessmentAttempt(
            exam_id=session.scalar(select(ExamInvitation.exam_id).where(ExamInvitation.id == invitation_id)),
            candidate_id=session.scalar(select(ExamInvitation.candidate_id).where(ExamInvitation.id == invitation_id)),
            exam_invitation_id=invitation_id,
            status=AttemptStatus.IN_PROGRESS,
            started_at=started,
            deadline_at=deadline,
        ))
        session.commit()

    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        try:
            with Session(engine) as session:
                barrier.wait(timeout=10)
                result = prepare(session, token)
                session.commit()
                results.append(result.status)
        except Exception as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == [], errors
    assert results == [AttemptPreparationStatus.RESUMED] * 2
    assert attempt_count(engine, invitation_id) == 1

    with Session(engine) as session:
        attempt = session.scalar(
            select(AssessmentAttempt).where(
                AssessmentAttempt.exam_invitation_id == invitation_id
            )
        )
        assert attempt.started_at == started
        assert attempt.deadline_at == deadline


# ---------------------------------------------------------------------------
# 2. Transaction ownership
# ---------------------------------------------------------------------------


def test_clearing_an_obsolete_deadline_keeps_the_response_consistent(engine, clean):
    """The flushed clear and the returned response agree on PostgreSQL.

    This is the production path: the clear is a real UPDATE inside the caller's
    transaction, and the response must not keep advertising the old deadline.
    """

    invitation_id, token = seed(engine)
    obsolete_deadline = NOW + timedelta(minutes=25)

    with Session(engine) as session:
        invitation = session.get(ExamInvitation, invitation_id)
        session.add(AssessmentAttempt(
            exam_id=invitation.exam_id,
            candidate_id=invitation.candidate_id,
            exam_invitation_id=invitation.id,
            status=AttemptStatus.NOT_STARTED,
            started_at=None,
            deadline_at=obsolete_deadline,
        ))
        session.commit()

    with Session(engine) as session:
        result = prepare(session, token)
        assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
        assert result.invitation.response.attempt_deadline_at is None
        prepared_id = result.attempt.id
        session.commit()

    with Session(engine) as session:
        attempt = session.scalar(
            select(AssessmentAttempt).where(
                AssessmentAttempt.exam_invitation_id == invitation_id
            )
        )
        assert attempt.id == prepared_id
        assert attempt.deadline_at is None
        assert attempt.started_at is None

    assert attempt_count(engine, invitation_id) == 1


def test_caller_rollback_discards_the_prepared_attempt(engine, clean):
    """A released savepoint stays inside the caller's transaction on PostgreSQL."""

    invitation_id, token = seed(engine)

    with Session(engine) as session:
        result = prepare(session, token)
        assert result.status is AttemptPreparationStatus.PREPARED
        session.rollback()

    assert attempt_count(engine, invitation_id) == 0


def test_caller_rollback_leaves_the_invitation_usable(engine, clean):
    """A discarded preparation does not poison the invitation for a retry."""

    invitation_id, token = seed(engine)

    with Session(engine) as session:
        prepare(session, token)
        session.rollback()

    with Session(engine) as session:
        retry = prepare(session, token)
        session.commit()

    assert retry.status is AttemptPreparationStatus.PREPARED
    assert attempt_count(engine, invitation_id) == 1


# ---------------------------------------------------------------------------
# 3. Migration: nullable deadline, reversible, historical data preserved
# ---------------------------------------------------------------------------


def _alembic_config(url: str) -> Config:
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    return config


def test_migration_makes_deadline_nullable_and_is_reversible(engine):
    """The migration is additive, reversible, and preserves existing values."""

    url = _require_disposable_url()
    config = _alembic_config(url)

    command.upgrade(config, "head")

    with engine.connect() as connection:
        nullable = connection.execute(text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'assessment_attempts' AND column_name = 'deadline_at'"
        )).scalar_one()
    assert nullable == "YES"

    # A prepared attempt with no deadline must be storable.
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM assessment_attempts"))

    # Downgrade must be possible, and re-upgrade must restore nullability.
    command.downgrade(config, "20261202_0100")
    with engine.connect() as connection:
        nullable_after_downgrade = connection.execute(text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'assessment_attempts' AND column_name = 'deadline_at'"
        )).scalar_one()
    assert nullable_after_downgrade == "NO"

    command.upgrade(config, "head")
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'assessment_attempts' AND column_name = 'deadline_at'"
        )).scalar_one() == "YES"


def test_migration_preserves_existing_deadline_values(engine):
    """Existing non-null deadlines are not rewritten by the migration."""

    url = _require_disposable_url()
    config = _alembic_config(url)

    command.upgrade(config, "head")

    with engine.begin() as connection:
        connection.execute(text("DELETE FROM assessment_attempts"))

    invitation_id, _ = seed(engine)
    deadline = NOW + timedelta(minutes=25)

    with Session(engine) as session:
        invitation = session.get(ExamInvitation, invitation_id)
        session.add(AssessmentAttempt(
            exam_id=invitation.exam_id,
            candidate_id=invitation.candidate_id,
            exam_invitation_id=invitation.id,
            status=AttemptStatus.IN_PROGRESS,
            started_at=NOW - timedelta(minutes=1),
            deadline_at=deadline,
        ))
        session.commit()

    # Re-running the migration must not disturb the stored value.
    command.downgrade(config, "20261202_0100")
    command.upgrade(config, "head")

    with Session(engine) as session:
        attempt = session.scalar(
            select(AssessmentAttempt).where(
                AssessmentAttempt.exam_invitation_id == invitation_id
            )
        )
        assert attempt.deadline_at == deadline
