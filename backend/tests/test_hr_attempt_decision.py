"""Service tests for the Issue #161 HR attempt decision service.

These tests run against real SQLAlchemy sessions over in-memory SQLite, following
the established exam-service test pattern: the schema is created from explicit
DDL that mirrors the ORM constraints, foreign keys are enforced, and the ORM
models are used for every read and write. Nothing about the eligibility rule, the
decision value set, the administrator association, or the rollback behaviour is
simulated.

Why the DDL is written by hand
------------------------------
``Base.metadata.create_all()`` must not be used here, for the reason recorded in
``test_exam_publication.py`` and ``test_exam_cancellation.py``: the production
schema enforces "at most one correct option per question" with a **partial**
unique index, and SQLite compiles that index without its ``WHERE`` clause. The
DDL below mirrors the existing snapshot tests and omits that index. It is
otherwise the real thing -- the column types, the ``hr_decision`` consistency
check, the composite invitation foreign key, and the ``users`` foreign key on
``hr_decided_by_id`` all match what the models declare. Tables this service does
not touch are omitted, except ``attempt_events``, which exists so a test can
prove the service writes no event.

What these tests do and do not prove
------------------------------------
SQLite ignores ``FOR UPDATE``, so this file verifies behaviour, not the
PostgreSQL locking guarantee. ``test_decision_reads_the_attempt_for_update``
asserts the statement is built in the locking form with ``populate_existing``,
compiled for PostgreSQL. **No test here demonstrates row-lock serialization
against a real server**, and none is claimed: that would need a real server, a
second connection, and a blocked transaction.

The rollback tests assert the *committed* state after a failure, which is the
only claim that matters: a flush that is later rolled back changed nothing.

Scope boundaries asserted here
------------------------------
The service writes exactly three columns and nothing else: the attempt status,
``completed_at``, ``deadline_at``, ``official_score``, and ``max_score`` are read
back unchanged after a decision, and no ``attempt_events`` row appears. FR-30
makes the decision an HR judgement, so a decision is never derived from a score,
an event count, or a recording state.
"""

import os
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole  # noqa: E402
from app.models.assessment_attempt import (  # noqa: E402
    AssessmentAttempt,
    AttemptStatus,
    HRDecision,
)
from app.models.attempt_event import AttemptEvent  # noqa: E402
from app.models.candidate import Candidate  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_invitation import ExamInvitation, InvitationStatus  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services.exam_cancellation import (  # noqa: E402
    CANCELLABLE_ATTEMPT_STATUSES,
)
from app.services.hr_attempt_decision import (  # noqa: E402
    ELIGIBLE_ATTEMPT_STATUSES,
    RECORDABLE_HR_DECISIONS,
    HRAttemptDecisionAuthorizationError,
    HRAttemptDecisionError,
    HRAttemptDecisionIneligibleStatusError,
    HRAttemptDecisionInvalidDecisionError,
    HRAttemptDecisionNotFoundError,
    record_hr_decision,
    require_hr_decision_access,
)
from app.services.user_session import AuthenticatedHR  # noqa: E402

NOW = datetime(2026, 12, 13, 10, 30, tzinfo=timezone.utc)
LATER = NOW + timedelta(hours=3)
AVAILABLE_FROM = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
AVAILABLE_UNTIL = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)

SCHEMA_DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, "
    "role VARCHAR(32) CHECK (role IS NULL OR role IN "
    "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))",
    "CREATE TABLE exam_templates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, "
    "description TEXT, created_by_hr_user_id INTEGER NOT NULL, "
    "created_at DATETIME, updated_at DATETIME, "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(name) >= 1))",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, available_until DATETIME NOT NULL, "
    "created_by_hr_user_id INTEGER NOT NULL, "
    "FOREIGN KEY(exam_template_id) REFERENCES exam_templates(id), "
    "FOREIGN KEY(created_by_hr_user_id) REFERENCES users(id), "
    "CHECK(length(trim(name)) >= 1), "
    "CHECK(duration_minutes >= 20 AND duration_minutes <= 25), "
    "CHECK(available_until > available_from))",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50), "
    "CHECK(length(trim(first_name)) >= 1), "
    "CHECK(length(trim(last_name)) >= 1))",
    "CREATE TABLE exam_invitations ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_id INTEGER NOT NULL, "
    "exam_id INTEGER NOT NULL, token_hash VARCHAR(64) NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Pending', created_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, failed_identity_attempts INTEGER NOT NULL DEFAULT 0, "
    "identity_locked_until DATETIME, identity_verified_at DATETIME, "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "UNIQUE(token_hash), UNIQUE(id, candidate_id, exam_id), UNIQUE(id, exam_id), "
    "CHECK(failed_identity_attempts >= 0))",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Not Started', "
    "created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, started_at DATETIME, "
    "completed_at DATETIME, deadline_at DATETIME, "
    "current_question_position INTEGER, official_score NUMERIC(10,2), "
    "max_score NUMERIC(10,2), hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', "
    "hr_decided_by_id INTEGER, hr_decision_updated_at DATETIME, "
    "active_session_id_hash VARCHAR(64), previous_session_id_hash VARCHAR(64), session_generation INTEGER NOT NULL DEFAULT 0, "
    "FOREIGN KEY(exam_invitation_id, candidate_id, exam_id) "
    "REFERENCES exam_invitations(id, candidate_id, exam_id), "
    "FOREIGN KEY(exam_id) REFERENCES exams(id), "
    "FOREIGN KEY(candidate_id) REFERENCES candidates(id), "
    "FOREIGN KEY(hr_decided_by_id) REFERENCES users(id), "
    "UNIQUE(exam_invitation_id), UNIQUE(id, exam_invitation_id), "
    "CHECK(current_question_position IS NULL OR current_question_position >= 1), "
    "CHECK((hr_decision = 'Unset' AND hr_decided_by_id IS NULL "
    "AND hr_decision_updated_at IS NULL) OR (hr_decision <> 'Unset' "
    "AND hr_decided_by_id IS NOT NULL AND hr_decision_updated_at IS NOT NULL)))",
    "CREATE TABLE attempt_events ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id INTEGER NOT NULL, "
    "event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, "
    "duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}', "
    "FOREIGN KEY(attempt_id) REFERENCES assessment_attempts(id))",
)


@pytest.fixture
def db():
    """Yield a session over an in-memory SQLite database with explicit DDL."""

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        for statement in SCHEMA_DDL:
            connection.exec_driver_sql(statement)

    # ``expire_on_commit=False`` and ``autoflush=False`` mirror ``SessionLocal``
    # in production.
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def make_hr(
    db: Session,
    *,
    username: str = "hr1",
    role: HRRole | str | None = HRRole.HR,
) -> User:
    """Persist one staff account, with the role written after the flush.

    ``role`` is written separately because ``User.role`` is nullable and the
    service must fail closed on an account whose role is missing or unusable.
    """

    user = User(
        username=username,
        password_hash="hash",
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    user.role = role.value if isinstance(role, HRRole) else role
    db.commit()
    return user


def make_actor(
    db: Session,
    *,
    username: str = "hr1",
    role: HRRole | str | None = HRRole.HR,
) -> AuthenticatedHR:
    """Build the authenticated identity the session dependency would produce."""

    user = make_hr(db, username=username, role=role)
    resolved = role if isinstance(role, HRRole) else None
    return AuthenticatedHR(hr_user=user, role=resolved, session=None)


def make_exam(db: Session, creator_id: int, *, name: str = "Decision Exam") -> Exam:
    exam = Exam(
        name=name,
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=AVAILABLE_FROM,
        available_until=AVAILABLE_UNTIL,
        created_by_hr_user_id=creator_id,
    )
    db.add(exam)
    db.flush()
    return exam


def make_candidate(db: Session, *, first_name: str = "Nima") -> Candidate:
    candidate = Candidate(first_name=first_name, last_name="Karimi")
    db.add(candidate)
    db.flush()
    return candidate


def make_attempt(
    db: Session,
    exam: Exam,
    candidate: Candidate,
    *,
    status: AttemptStatus = AttemptStatus.SUBMITTED,
    official_score: object | None = None,
    max_score: object | None = None,
    completed_at: datetime | None = NOW,
) -> AssessmentAttempt:
    """Persist one attempt in the supplied lifecycle status."""

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=f"token-{candidate.id}-{exam.id}",
        status=InvitationStatus.ACCEPTED,
        created_at=AVAILABLE_FROM,
        expires_at=AVAILABLE_UNTIL,
    )
    db.add(invitation)
    db.flush()

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=NOW - timedelta(minutes=25),
        completed_at=completed_at,
        deadline_at=NOW,
        official_score=official_score,
        max_score=max_score,
    )
    db.add(attempt)
    db.commit()
    return attempt


def seed(
    db: Session,
    *,
    status: AttemptStatus = AttemptStatus.SUBMITTED,
    actor_role: HRRole | str | None = HRRole.HR,
) -> tuple[AuthenticatedHR, AssessmentAttempt]:
    """Create an actor and one attempt in the requested status."""

    actor = make_actor(db, role=actor_role)
    exam = make_exam(db, actor.hr_user.id)
    candidate = make_candidate(db)
    attempt = make_attempt(db, exam, candidate, status=status)
    return actor, attempt


def decision_columns(db: Session, attempt_id: int) -> tuple:
    """Read the three decision columns back from the database, not the ORM cache."""

    db.expire_all()
    row = db.execute(
        select(
            AssessmentAttempt.hr_decision,
            AssessmentAttempt.hr_decided_by_id,
            AssessmentAttempt.hr_decision_updated_at,
        ).where(AssessmentAttempt.id == attempt_id)
    ).one()
    return row.hr_decision, row.hr_decided_by_id, row.hr_decision_updated_at


def as_utc(value: datetime) -> datetime:
    """Normalize a persisted timestamp, which SQLite returns naive."""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# The two value sets
# ---------------------------------------------------------------------------


def test_eligible_statuses_are_exactly_the_three_reviewable_endings() -> None:
    """FR-30 names three statuses, and this service states its own set."""

    assert ELIGIBLE_ATTEMPT_STATUSES == {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    }


def test_eligible_statuses_are_the_complement_of_the_cancellable_pair() -> None:
    """The two sets answer different questions and must not be shared.

    ``exam_cancellation`` moves ``Not Started`` and ``In Progress``; this service
    decides on the three endings. ``Cancelled`` is in neither, which is the point:
    a cancelled attempt accepts no decision and is never moved by cancellation.
    """

    assert ELIGIBLE_ATTEMPT_STATUSES.isdisjoint(CANCELLABLE_ATTEMPT_STATUSES)
    assert AttemptStatus.CANCELLED not in ELIGIBLE_ATTEMPT_STATUSES
    assert AttemptStatus.CANCELLED not in CANCELLABLE_ATTEMPT_STATUSES


def test_recordable_decisions_exclude_unset() -> None:
    """``Unset`` is the column's initial state, not a decision."""

    assert RECORDABLE_HR_DECISIONS == {
        HRDecision.ACCEPTED,
        HRDecision.REJECTED,
        HRDecision.NEEDS_REVIEW,
    }
    assert HRDecision.UNSET not in RECORDABLE_HR_DECISIONS


# ---------------------------------------------------------------------------
# Eligible statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    ],
    ids=["submitted", "timed-out", "interrupted"],
)
def test_each_eligible_status_accepts_a_decision(db, status) -> None:
    """All three FR-30 statuses accept a decision."""

    actor, attempt = seed(db, status=status)

    result = record_hr_decision(
        db,
        actor,
        attempt_id=attempt.id,
        decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    assert result.id == attempt.id
    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.ACCEPTED
    assert decided_by_id == actor.hr_user.id
    assert as_utc(updated_at) == NOW


# ---------------------------------------------------------------------------
# Valid decisions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision",
    [HRDecision.ACCEPTED, HRDecision.REJECTED, HRDecision.NEEDS_REVIEW],
    ids=["accepted", "rejected", "needs-review"],
)
def test_each_valid_decision_is_persisted(db, decision) -> None:
    """All three recordable decisions persist, including the two-word value."""

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=decision, now_fn=lambda: NOW
    )

    stored, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert stored is decision
    assert decided_by_id == actor.hr_user.id
    assert as_utc(updated_at) == NOW


@pytest.mark.parametrize(
    "decision",
    ["Accepted", "Rejected", "Needs Review"],
    ids=["accepted-string", "rejected-string", "needs-review-string"],
)
def test_the_exact_persisted_value_is_accepted(db, decision) -> None:
    """A schema-validated payload arrives as the stored string, not the member."""

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=decision, now_fn=lambda: NOW
    )

    stored, _, _ = decision_columns(db, attempt.id)
    assert stored.value == decision


# ---------------------------------------------------------------------------
# Ineligible statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
        AttemptStatus.CANCELLED,
    ],
    ids=["not-started", "in-progress", "cancelled"],
)
def test_each_ineligible_status_is_refused(db, status) -> None:
    """FR-30 leaves these three "not recorded", so nothing is written."""

    actor, attempt = seed(db, status=status)

    with pytest.raises(HRAttemptDecisionIneligibleStatusError) as raised:
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    assert raised.value.current_status is status
    assert isinstance(raised.value, HRAttemptDecisionError)
    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_an_ineligible_refusal_does_not_change_the_attempt_status(db) -> None:
    """The refusal is a read, not a lifecycle transition."""

    actor, attempt = seed(db, status=AttemptStatus.IN_PROGRESS)

    with pytest.raises(HRAttemptDecisionIneligibleStatusError):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.REJECTED,
            now_fn=lambda: NOW,
        )

    db.expire_all()
    stored = db.get(AssessmentAttempt, attempt.id)
    assert stored.status is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# Invalid decision values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decision",
    [
        HRDecision.UNSET,
        "Unset",
        "Passed",
        "accepted",
        "",
        None,
        1,
        True,
        ["Accepted"],
    ],
    ids=[
        "unset-member",
        "unset-string",
        "unknown-value",
        "wrong-case",
        "empty-string",
        "none",
        "integer",
        "boolean",
        "list",
    ],
)
def test_invalid_decision_values_are_refused(db, decision) -> None:
    """``Unset`` and anything that is not a recordable decision are refused."""

    actor, attempt = seed(db)

    with pytest.raises(HRAttemptDecisionInvalidDecisionError):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=decision, now_fn=lambda: NOW
        )

    decision_value, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision_value is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_an_invalid_decision_is_refused_before_the_database_is_touched(db) -> None:
    """Validation runs before the lock, so a refused value holds no row lock."""

    actor, attempt = seed(db)

    statements: list[str] = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    with pytest.raises(HRAttemptDecisionInvalidDecisionError):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.UNSET,
            now_fn=lambda: NOW,
        )

    assert not [sql for sql in statements if "assessment_attempts" in sql]


def test_an_unauthorized_actor_is_refused_before_the_database_is_touched(db) -> None:
    """Authorization runs before the lock, so a refused identity writes nothing."""

    actor, attempt = seed(db, actor_role="TechnicalSupport")

    statements: list[str] = []
    rollbacks: list[int] = []

    @event.listens_for(db.bind, "before_cursor_execute")
    def capture_sql(connection, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    db.rollback = record_rollback

    with pytest.raises(HRAttemptDecisionAuthorizationError):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    db.rollback = real_rollback
    assert not [sql for sql in statements if "assessment_attempts" in sql]
    # A domain refusal is not a database failure, so no rollback is owed.
    assert not rollbacks


# ---------------------------------------------------------------------------
# Authenticated administrator association
# ---------------------------------------------------------------------------


def test_the_administrator_comes_from_the_authenticated_identity(db) -> None:
    """``hr_decided_by_id`` is the actor's persisted id, not a caller argument."""

    actor, attempt = seed(db)
    other = make_hr(db, username="hr2", role=HRRole.HR_ADMIN)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    _, decided_by_id, _ = decision_columns(db, attempt.id)
    assert decided_by_id == actor.hr_user.id
    assert decided_by_id != other.id


def test_the_function_accepts_no_administrator_argument() -> None:
    """The signature itself is the guarantee: there is no id to smuggle in.

    A caller cannot pass an administrator id even by accident, so the only
    administrator that can be recorded is the authenticated one. This asserts the
    signature rather than a behaviour, because the absence of the parameter is
    what makes the rule unbreakable.
    """

    import inspect

    parameters = inspect.signature(record_hr_decision).parameters
    assert "decided_by_id" not in parameters
    assert "hr_user_id" not in parameters
    assert "user_id" not in parameters
    assert "actor" in parameters
    assert "attempt_id" in parameters
    assert "decision" in parameters


@pytest.mark.parametrize(
    "role",
    [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT],
    ids=["hr", "hr-admin", "hr-management"],
)
def test_every_hr_role_may_record_a_decision(db, role) -> None:
    """The PRD role table gives all three persisted HR roles assessment authority."""

    actor, attempt = seed(db, actor_role=role)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.NEEDS_REVIEW,
        now_fn=lambda: NOW,
    )

    _, decided_by_id, _ = decision_columns(db, attempt.id)
    assert decided_by_id == actor.hr_user.id


@pytest.mark.parametrize(
    "role",
    ["TechnicalSupport", "candidate", None],
    ids=["technical-support", "candidate", "missing"],
)
def test_a_non_hr_role_is_refused(db, role) -> None:
    """A role that is not an ``HRRole`` fails closed."""

    actor, attempt = seed(db, actor_role=role)

    with pytest.raises(HRAttemptDecisionAuthorizationError):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


@pytest.mark.parametrize(
    "role",
    ["HRAdmin ", " hr", "HRADMIN", ""],
    ids=["trailing-space", "leading-space", "wrong-case", "blank"],
)
def test_a_role_string_that_is_not_an_hr_role_member_is_refused(db, role) -> None:
    """A padded or mis-cased role string is not an ``HRRole``, so it fails closed.

    The identity is built directly rather than persisted, because the ``users``
    check constraint would refuse these values at insert. That is the point: the
    service does not trim, case-fold, or otherwise repair a role string into an
    authorization, so an identity carrying one is refused rather than accepted by
    normalization.
    """

    actor, attempt = seed(db)
    forged = AuthenticatedHR(hr_user=actor.hr_user, role=role, session=None)

    with pytest.raises(HRAttemptDecisionAuthorizationError):
        record_hr_decision(
            db, forged, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_require_hr_decision_access_returns_the_resolved_role(db) -> None:
    """The gate is reusable and reports what it resolved."""

    actor = make_actor(db, role=HRRole.HR_ADMIN)
    assert require_hr_decision_access(actor) is HRRole.HR_ADMIN


def test_an_identity_without_a_usable_account_id_is_refused(db) -> None:
    """A forged identity with no persisted id cannot be recorded as the decider."""

    actor, attempt = seed(db)
    forged = AuthenticatedHR(hr_user=None, role=HRRole.HR, session=None)

    with pytest.raises(HRAttemptDecisionAuthorizationError):
        record_hr_decision(
            db, forged, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


# ---------------------------------------------------------------------------
# Server-generated timestamp
# ---------------------------------------------------------------------------


def test_the_timestamp_comes_from_the_server_clock(db) -> None:
    """``hr_decision_updated_at`` is generated here, never supplied by the caller."""

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    _, _, updated_at = decision_columns(db, attempt.id)
    assert as_utc(updated_at) == NOW


def test_the_default_clock_is_the_current_utc_instant(db) -> None:
    """With no injected clock the stamp is the real server time, in UTC."""

    actor, attempt = seed(db)

    before = datetime.now(timezone.utc)
    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED
    )
    after = datetime.now(timezone.utc)

    _, _, updated_at = decision_columns(db, attempt.id)
    stamped = as_utc(updated_at)
    assert before <= stamped <= after


def test_a_naive_clock_reading_is_stored_as_utc(db) -> None:
    """The project convention is UTC, so a naive reading is attached to UTC."""

    actor, attempt = seed(db)
    naive = datetime(2026, 12, 13, 10, 30)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: naive,
    )

    _, _, updated_at = decision_columns(db, attempt.id)
    assert as_utc(updated_at) == NOW


def test_the_clock_is_read_once_after_the_row_lock(db, monkeypatch) -> None:
    """One reading serves the one stamp, and it happens after the lock.

    A reading taken before the lock could be stale by the length of the wait, so
    the order is part of the contract rather than an implementation detail.
    """

    from app.services import hr_attempt_decision as module

    actor, attempt = seed(db)
    events: list[str] = []

    real_lock = module._lock_attempt

    def lock_then_record(session, attempt_id):
        events.append("lock")
        return real_lock(session, attempt_id)

    def clock():
        events.append("clock")
        return NOW

    monkeypatch.setattr(module, "_lock_attempt", lock_then_record)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED, now_fn=clock
    )

    assert events == ["lock", "clock"]


# ---------------------------------------------------------------------------
# Replacement of previous metadata
# ---------------------------------------------------------------------------


def test_a_new_decision_replaces_all_three_columns(db) -> None:
    """The latest decision replaces the value, the administrator, and the instant."""

    first = make_actor(db, username="first", role=HRRole.HR)
    second = make_actor(db, username="second", role=HRRole.HR_ADMIN)
    exam = make_exam(db, first.hr_user.id)
    candidate = make_candidate(db)
    attempt = make_attempt(db, exam, candidate)

    record_hr_decision(
        db, first, attempt_id=attempt.id, decision=HRDecision.NEEDS_REVIEW,
        now_fn=lambda: NOW,
    )
    record_hr_decision(
        db, second, attempt_id=attempt.id, decision=HRDecision.REJECTED,
        now_fn=lambda: LATER,
    )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.REJECTED
    assert decided_by_id == second.hr_user.id
    assert as_utc(updated_at) == LATER


def test_repeating_the_same_decision_still_moves_the_timestamp(db) -> None:
    """A repeat is a real update: the instant means "when this was last set"."""

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )
    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: LATER,
    )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.ACCEPTED
    assert decided_by_id == actor.hr_user.id
    assert as_utc(updated_at) == LATER


def test_replacement_does_not_create_a_history_row(db) -> None:
    """Issue #161 asks for the latest decision, explicitly not a history.

    The only row that changes is the attempt itself: no second attempt row, no
    event row, and no decision table exists to write to.
    """

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )
    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.REJECTED,
        now_fn=lambda: LATER,
    )

    assert db.scalar(select(AssessmentAttempt).where(AssessmentAttempt.id == attempt.id))
    assert len(db.scalars(select(AssessmentAttempt)).all()) == 1
    assert db.scalars(select(AttemptEvent)).all() == []


def test_a_decision_does_not_touch_the_status_or_the_scores(db) -> None:
    """FR-30 makes the decision metadata about an ended attempt, not a transition."""

    actor = make_actor(db)
    exam = make_exam(db, actor.hr_user.id)
    candidate = make_candidate(db)
    attempt = make_attempt(
        db,
        exam,
        candidate,
        status=AttemptStatus.TIMED_OUT,
        official_score=17,
        max_score=20,
        completed_at=NOW - timedelta(minutes=1),
    )
    original_completed_at = as_utc(attempt.completed_at)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    db.expire_all()
    stored = db.get(AssessmentAttempt, attempt.id)
    assert stored.status is AttemptStatus.TIMED_OUT
    assert stored.official_score == 17
    assert stored.max_score == 20
    assert as_utc(stored.completed_at) == original_completed_at
    assert as_utc(stored.deadline_at) == NOW


def test_the_decision_is_not_derived_from_the_score(db) -> None:
    """A high score does not become ``Accepted`` and a low one does not become ``Rejected``.

    The service is given the decision; it never computes one. Two attempts with
    opposite scores receive the same requested decision.
    """

    actor = make_actor(db)
    exam = make_exam(db, actor.hr_user.id)
    high = make_attempt(
        db, exam, make_candidate(db, first_name="High"),
        official_score=20, max_score=20,
    )
    low = make_attempt(
        db, exam, make_candidate(db, first_name="Low"),
        official_score=0, max_score=20,
    )

    record_hr_decision(
        db, actor, attempt_id=high.id, decision=HRDecision.REJECTED,
        now_fn=lambda: NOW,
    )
    record_hr_decision(
        db, actor, attempt_id=low.id, decision=HRDecision.REJECTED,
        now_fn=lambda: NOW,
    )

    assert decision_columns(db, high.id)[0] is HRDecision.REJECTED
    assert decision_columns(db, low.id)[0] is HRDecision.REJECTED


# ---------------------------------------------------------------------------
# Nonexistent attempt
# ---------------------------------------------------------------------------


def test_a_missing_attempt_is_refused(db) -> None:
    """No attempt has that id, so nothing is written."""

    actor = make_actor(db)

    with pytest.raises(HRAttemptDecisionNotFoundError):
        record_hr_decision(
            db, actor, attempt_id=9999, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )


def test_a_missing_attempt_is_a_distinct_domain_error(db) -> None:
    """The caller can tell "no such attempt" from "wrong status"."""

    actor = make_actor(db)

    with pytest.raises(HRAttemptDecisionNotFoundError) as raised:
        record_hr_decision(
            db, actor, attempt_id=9999, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    assert isinstance(raised.value, HRAttemptDecisionError)
    assert not isinstance(raised.value, HRAttemptDecisionIneligibleStatusError)


def test_a_missing_attempt_does_not_roll_the_session_back(db) -> None:
    """A domain refusal is not a database failure, so no rollback is owed."""

    actor = make_actor(db)
    rollbacks: list[int] = []
    real_rollback = db.rollback

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    db.rollback = record_rollback

    with pytest.raises(HRAttemptDecisionNotFoundError):
        record_hr_decision(
            db, actor, attempt_id=9999, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    db.rollback = real_rollback
    assert not rollbacks


# ---------------------------------------------------------------------------
# Transaction and database failures
# ---------------------------------------------------------------------------


def test_flush_failure_rolls_back_and_propagates(db, monkeypatch) -> None:
    """A failure at the flush discards the unit of work and re-raises unchanged.

    The flush is the one step that writes the three columns, so this is the path
    where a partial decision could survive. The assertion is that the session is
    left usable and holds no decision.
    """

    actor, attempt = seed(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_flush(*_args, **_kwargs):
        raise Boom("flush exploded")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(Boom):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    monkeypatch.undo()
    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_a_failed_flush_leaves_no_partial_decision_in_memory(db, monkeypatch) -> None:
    """The rollback restores the ORM state, so a later commit writes nothing.

    This is the claim that matters for "no partial updates": a caller that
    catches the failure and commits must not persist a decision whose
    administrator or instant never landed.
    """

    actor, attempt = seed(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_flush(*_args, **_kwargs):
        raise Boom("flush exploded")

    monkeypatch.setattr(db, "flush", failing_flush)
    with pytest.raises(Boom):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.REJECTED,
            now_fn=lambda: NOW,
        )
    monkeypatch.undo()

    # The caller commits after catching the failure.
    db.commit()

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_row_lock_failure_rolls_back_and_propagates(db, monkeypatch) -> None:
    """A failure at the lock read discards the unit of work and re-raises."""

    actor, attempt = seed(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_lock(*_args, **_kwargs):
        raise Boom("lock read exploded")

    monkeypatch.setattr(
        "app.services.hr_attempt_decision._lock_attempt", failing_lock
    )

    with pytest.raises(Boom):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_rollback_is_called_on_a_database_failure(db, monkeypatch) -> None:
    """The service discards the failed unit of work rather than leaving it open."""

    actor, attempt = seed(db)
    rollbacks: list[int] = []
    real_rollback = db.rollback

    class Boom(SQLAlchemyError):
        pass

    def failing_flush(*_args, **_kwargs):
        raise Boom("boom")

    def record_rollback() -> None:
        rollbacks.append(1)
        real_rollback()

    monkeypatch.setattr(db, "flush", failing_flush)
    db.rollback = record_rollback

    with pytest.raises(Boom):
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    db.rollback = real_rollback
    assert rollbacks, "a database failure must roll the session back"


def test_a_database_failure_is_not_converted_into_a_domain_error(
    db, monkeypatch
) -> None:
    """A database failure is a database failure, not a decision refusal."""

    actor, attempt = seed(db)

    class Boom(SQLAlchemyError):
        pass

    def failing_flush(*_args, **_kwargs):
        raise Boom("boom")

    monkeypatch.setattr(db, "flush", failing_flush)

    with pytest.raises(Boom) as raised:
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    assert not isinstance(raised.value, HRAttemptDecisionError)


def test_the_consistency_constraint_refuses_a_decision_without_a_decider(db) -> None:
    """The database is the second guarantee that the three columns move together.

    The service always writes all three, so this test reaches past it to prove the
    constraint would reject a decision that named no administrator. It is the
    negative control for the "all three together" rule.
    """

    actor, attempt = seed(db)

    with pytest.raises(IntegrityError):
        db.execute(
            text(
                "UPDATE assessment_attempts SET hr_decision = 'Accepted', "
                "hr_decided_by_id = NULL, hr_decision_updated_at = NULL "
                "WHERE id = :attempt_id"
            ),
            {"attempt_id": attempt.id},
        )
    db.rollback()

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


def test_the_service_does_not_commit(db) -> None:
    """The caller owns the transaction, so a rollback must discard the decision."""

    actor, attempt = seed(db)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    # The columns are written in the open transaction.
    assert decision_columns(db, attempt.id)[0] is HRDecision.ACCEPTED

    db.rollback()

    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None


# ---------------------------------------------------------------------------
# Locking intent
# ---------------------------------------------------------------------------


def test_decision_reads_the_attempt_for_update(db, monkeypatch) -> None:
    """The attempt is read with ``FOR UPDATE`` and ``populate_existing``.

    SQLite strips ``FOR UPDATE`` before execution, so the cursor hook cannot see
    it. Capturing the statement itself and compiling it for PostgreSQL is what
    proves the service builds a locking read that re-reads the row.
    """

    from sqlalchemy.dialects import postgresql

    actor, attempt = seed(db)

    captured: list = []
    real_scalars = db.scalars

    def spy(statement, *args, **kwargs):
        captured.append(statement)
        return real_scalars(statement, *args, **kwargs)

    monkeypatch.setattr(db, "scalars", spy)

    record_hr_decision(
        db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
        now_fn=lambda: NOW,
    )

    compiled = [
        " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        for statement in captured
    ]
    attempt_reads = [sql for sql in compiled if "FROM assessment_attempts" in sql]
    assert attempt_reads, "the attempt was never read"
    assert "FOR UPDATE" in attempt_reads[0].upper()

    options = captured[0].get_execution_options()
    assert options.get("populate_existing") is True


def test_the_locked_read_decides_the_status_not_a_stale_copy(db, monkeypatch) -> None:
    """The status is read from the locked row, not from the identity map.

    The row is changed to ``Cancelled`` through the same Session, in the same
    transaction, immediately before the lock is taken. It is not a second
    connection and not a committed write from another transaction, so this does
    not demonstrate lock serialization. What it does demonstrate is the decision
    path: the service acts on the row as it is at lock time, so a status that is
    no longer eligible by then is refused.
    """

    from app.services import hr_attempt_decision as module

    actor, attempt = seed(db, status=AttemptStatus.SUBMITTED)

    real_lock = module._lock_attempt

    def lock_after_race(session: Session, attempt_id: int):
        session.execute(
            text(
                "UPDATE assessment_attempts SET status = 'Cancelled' "
                "WHERE id = :attempt_id"
            ),
            {"attempt_id": attempt_id},
        )
        return real_lock(session, attempt_id)

    monkeypatch.setattr(module, "_lock_attempt", lock_after_race)

    with pytest.raises(HRAttemptDecisionIneligibleStatusError) as raised:
        record_hr_decision(
            db, actor, attempt_id=attempt.id, decision=HRDecision.ACCEPTED,
            now_fn=lambda: NOW,
        )

    assert raised.value.current_status is AttemptStatus.CANCELLED
    decision, decided_by_id, updated_at = decision_columns(db, attempt.id)
    assert decision is HRDecision.UNSET
    assert decided_by_id is None
    assert updated_at is None

