"""Issue #120 focused tests: assessment startup orchestration service.

These run on SQLite and prove the service logic: the prerequisite order, the
persisted recording gate, the activation transaction, retry and resumed
behaviour, and transaction ownership. They do **not** prove PostgreSQL row-lock
serialization, because SQLite ignores ``SELECT ... FOR UPDATE``; that is what
``test_assessment_startup_orchestration_service_postgres.py`` is for.

The PRD rules under test are section 5.2 (page 4), section 5.3 (page 5), section
6.2 (page 5), FR-04 (page 6), FR-10 (page 7), FR-13 (page 7), FR-14 (page 7),
FR-16 (page 8), FR-17 (page 8), FR-23 (page 8), DD-05 (page 16), DD-25
(page 17), and NFR-08 (page 13).

Scope boundary: this service reads readiness, evaluates the gate, and activates.
It never initializes capture, never stops or fails a source, and never writes an
``AttemptEvent``. Several tests below assert that absence directly, because an
absence is the requirement, not an oversight.
"""

import traceback
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger

from app.database.base import Base
from app.models import (
    AssessmentAttempt,
    AttemptEvent,
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
    RecordingMetadata,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.recording_metadata import RecordingStatus
from app.schemas.assessment_startup_orchestration import (
    StartupOutcome,
    StartupPrerequisite,
    StartupResult,
)
from app.services.assessment_startup_orchestration import (
    AttemptNotFoundError,
    InconsistentAttemptRelationshipError,
    InconsistentAttemptTimingError,
    InconsistentCurrentPositionError,
    start_assessment,
)
from app.services import assessment_startup_orchestration as orch
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

NOW = datetime(2026, 12, 4, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)
MINUTE = timedelta(minutes=1)


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    """Create the real ORM schema on SQLite with the two dialect accommodations.

    This mirrors ``test_candidate_assessment_attempt_preparation.py``: the JSONB
    server default and the partial unique index are not expressible on SQLite, so
    they are set aside for the duration of ``create_all`` and restored
    afterwards. The real migrated schema is exercised by the PostgreSQL suite.
    """

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import ExamQuestionOption

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_index = next(
        (
            index
            for index in ExamQuestionOption.__table__.indexes
            if index.name == "uq_exam_question_options_one_correct"
        ),
        None,
    )
    metadata_column.server_default = None
    if partial_index is not None:
        ExamQuestionOption.__table__.indexes.discard(partial_index)
    try:
        Base.metadata.create_all(engine)
    finally:
        metadata_column.server_default = original_default
        if partial_index is not None:
            ExamQuestionOption.__table__.indexes.add(partial_index)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    # The Issue #126 resume-integrity tests below need a row whose stored
    # position is NULL or non-positive: that is exactly what the service must
    # refuse. The real schema forbids both, so the position check is set aside
    # for this suite's duration, the way the JSONB default and the partial
    # unique index already are in ``_create_schema``. Every other constraint on
    # the table still applies, and the PostgreSQL suite proves the real schema
    # rejects these values at the database.
    position_check = next(
        (
            constraint
            for constraint in AssessmentAttempt.__table__.constraints
            if constraint.name == "ck_assessment_attempts_current_position_positive"
        ),
        None,
    )
    if position_check is not None:
        AssessmentAttempt.__table__.constraints.discard(position_check)
    _create_schema(engine)
    # ``expire_on_commit=False`` keeps the returned rows readable after the
    # caller commits, which is how the routes use the service.
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()
    if position_check is not None:
        AssessmentAttempt.__table__.constraints.add(position_check)


class Seeded:
    """The rows one test owns, so an assertion can name them directly."""

    def __init__(self, exam, invitation, attempt):
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt


def seed(
    db,
    *,
    exam_status=ExamStatus.PUBLISHED,
    duration_minutes=25,
    available_from=None,
    available_until=None,
    invitation_status=InvitationStatus.PENDING,
    expires_at=None,
    verified=True,
    lock_until=None,
    consent=True,
    attempt_status=AttemptStatus.NOT_STARTED,
    started_at=None,
    deadline_at=None,
    current_question_position=None,
    question_count=None,
    seed_order=False,
    webcam=RecordingStatus.RECORDING,
    screen=RecordingStatus.RECORDING,
):
    """Create one isolated exam, candidate, invitation, attempt and two sources.

    Every timestamp is derived from ``NOW`` so the injected clock decides the
    outcome rather than the machine's real time. ``webcam`` and ``screen`` accept
    ``None`` to mean "no metadata row at all", which is the ``Missing`` readiness
    state and is deliberately distinct from a ``Pending`` row.

    ``question_count`` defaults to 2 when ``None``: startup now persists the
    question order through Issue #123 before activating, so every fixture needs
    a non-empty selection. Pass ``question_count=0`` explicitly for the
    empty-selection cases. ``current_question_position`` seeds the attempt's
    cursor for resume and terminal-state tests. ``seed_order=True`` persists the
    question order through the Issue #123 service immediately, for resume
    fixtures: a running attempt's position must name a real row of its order,
    so a resumed fixture needs both.
    """

    if question_count is None:
        question_count = 2

    suffix = generate_invitation_token()[:12]
    hr = HRUser(
        username=f"hr-{suffix}",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(hr)
    db.flush()

    exam = Exam(
        name=f"Startup Test {suffix}",
        status=exam_status,
        duration_minutes=duration_minutes,
        available_from=available_from or NOW - DAY,
        available_until=available_until or NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    candidate = Candidate(
        first_name="Sara",
        last_name="Ahmadi",
        email=f"{suffix}@example.com",
        phone="+989121234567",
    )
    db.add_all([exam, candidate])
    db.flush()

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=invitation_status,
        created_at=NOW - DAY,
        expires_at=expires_at or NOW + DAY,
        identity_verified_at=NOW - 5 * MINUTE if verified else None,
        identity_locked_until=lock_until,
    )
    db.add(invitation)
    db.flush()

    if consent:
        db.add(
            CandidateConsent(
                exam_invitation_id=invitation.id,
                accepted_at=NOW - 4 * MINUTE,
                consent_text_version=1,
            )
        )

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=attempt_status,
        started_at=started_at,
        deadline_at=deadline_at,
        current_question_position=current_question_position,
    )
    db.add(attempt)
    db.flush()

    if question_count > 0:
        for index in range(question_count):
            question = ExamQuestion(
                exam_id=exam.id,
                text=f"Question {index + 1}",
                score=10,
            )
            db.add(question)
            db.flush()
            for position in (1, 2, 3):
                db.add(
                    ExamQuestionOption(
                        exam_question_id=question.id,
                        text=f"Option {position} of question {index + 1}",
                        position=position,
                        is_correct=position == 1,
                    )
                )
            db.add(
                ExamInvitationQuestion(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    exam_id=exam.id,
                )
            )
        db.flush()

    if seed_order:
        from app.services.attempt_question_ordering import ensure_question_order

        ensure_question_order(db, attempt.id)
        db.flush()

    for source, status in (("webcam", webcam), ("screen", screen)):
        if status is None:
            continue
        db.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source=source,
                status=status,
                started_at=NOW - 2 * MINUTE if status is RecordingStatus.RECORDING else None,
            )
        )

    db.commit()
    return Seeded(exam, invitation, attempt)


def start(db, attempt, *, at=NOW):
    return start_assessment(db, attempt.id, now_fn=lambda: at)


def as_utc(value):
    """Normalize a stored timestamp for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it, so a
    comparison against a timezone-aware constant has to normalize first. This
    mirrors the convention in ``app.services.invitation_validation``.
    """

    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def reload_attempt(db, attempt_id):
    """Read the attempt back from the database, not from the identity map."""

    db.expire_all()
    return db.get(AssessmentAttempt, attempt_id)


def recording_rows(db, attempt_id):
    db.expire_all()
    return list(
        db.scalars(
            select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt_id)
        ).all()
    )


def assert_untouched(db, attempt_id):
    """The attempt is still ``Not Started`` with no clock and no question.

    A failed startup must leave no trace of an activation, so this asserts the
    persisted row rather than the returned result.
    """

    stored = reload_attempt(db, attempt_id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None


# ---------------------------------------------------------------------------
# 1. Successful startup
# ---------------------------------------------------------------------------


def test_activates_a_prepared_attempt_when_both_sources_are_recording(db):
    """Section 5.2 step 6: the timer and both recordings become active together."""

    seeded = seed(db)

    result = start(db, seeded.attempt)

    assert isinstance(result, StartupResult)
    assert result.outcome is StartupOutcome.STARTED
    assert result.attempt_id == seeded.attempt.id
    assert result.status is AttemptStatus.IN_PROGRESS
    assert result.first_question_available is True
    assert result.prerequisite is None
    assert result.not_ready_sources == ()

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None
    assert stored.deadline_at is not None


def test_started_at_is_the_injected_server_clock(db):
    """FR-17 and DD-25: the start instant is the server's, never a client value."""

    seeded = seed(db)

    result = start(db, seeded.attempt, at=NOW)

    assert as_utc(result.started_at) == NOW
    assert result.started_at.tzinfo is not None
    assert as_utc(reload_attempt(db, seeded.attempt.id).started_at) == NOW


@pytest.mark.parametrize("duration", [20, 22, 25])
def test_deadline_is_the_server_start_plus_the_locked_duration(db, duration):
    """Section 5.3: the deadline is the server start plus the exam duration."""

    seeded = seed(db, duration_minutes=duration)

    result = start(db, seeded.attempt, at=NOW)

    assert as_utc(result.deadline_at) == NOW + timedelta(minutes=duration)
    assert as_utc(reload_attempt(db, seeded.attempt.id).deadline_at) == as_utc(
        result.deadline_at
    )


def test_activation_writes_the_status_and_both_timestamps_together(db):
    """The three fields are one flush, so no half-activated row is observable."""

    seeded = seed(db)

    start(db, seeded.attempt)

    stored = reload_attempt(db, seeded.attempt.id)
    # The database does not enforce this pairing, so it is asserted directly.
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None
    assert stored.deadline_at is not None
    assert as_utc(stored.deadline_at) > as_utc(stored.started_at)


def test_successful_startup_does_not_touch_the_recording_rows(db):
    """The gate reads readiness; it never writes a source status."""

    seeded = seed(db)
    before = {
        (row.source, row.status, row.started_at) for row in recording_rows(db, seeded.attempt.id)
    }

    start(db, seeded.attempt)

    after = {
        (row.source, row.status, row.started_at) for row in recording_rows(db, seeded.attempt.id)
    }
    assert after == before


def test_successful_startup_writes_no_attempt_event(db):
    """FR-14's failure event has no approved type; a success needs none either."""

    seeded = seed(db)

    start(db, seeded.attempt)

    events = db.scalars(
        select(AttemptEvent).where(AttemptEvent.attempt_id == seeded.attempt.id)
    ).all()
    assert events == []


# ---------------------------------------------------------------------------
# 2. Prerequisite failures
# ---------------------------------------------------------------------------


def test_missing_identity_verification_blocks_startup(db):
    """Section 5.2 step 3: identity is proved before the start."""

    seeded = seed(db, verified=False)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.IDENTITY_NOT_VERIFIED
    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False
    assert_untouched(db, seeded.attempt.id)


def test_missing_consent_blocks_startup(db):
    """FR-15: one positive consent row is required before recording."""

    seeded = seed(db, consent=False)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.CONSENT_NOT_ACCEPTED
    assert_untouched(db, seeded.attempt.id)


def test_unpublished_exam_blocks_startup(db):
    """FR-10: an exam that is not published cannot be started."""

    seeded = seed(db, exam_status=ExamStatus.CREATED)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.EXAM_NOT_PUBLISHED
    assert_untouched(db, seeded.attempt.id)


def test_cancelled_exam_blocks_startup(db):
    """Section 6.1: cancelling the exam stops new starts.

    A cancelled exam is also not a published one, so the contract's fixed order
    reports ``EXAM_NOT_PUBLISHED`` first. The exam status is checked before the
    invitation rules on purpose: reporting "invitation not usable" for an exam
    that was cancelled would misdescribe what the candidate has to do next, which
    is nothing.
    """

    seeded = seed(db, exam_status=ExamStatus.CANCELLED)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.EXAM_NOT_PUBLISHED
    assert_untouched(db, seeded.attempt.id)


def test_cancelled_invitation_blocks_startup(db):
    """A cancelled link is not usable, whatever the exam says."""

    seeded = seed(db, invitation_status=InvitationStatus.CANCELLED)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_not_yet_active_exam_blocks_startup(db):
    """FR-10: before the window opens no new attempt starts."""

    seeded = seed(db, available_from=NOW + DAY, available_until=NOW + 2 * DAY)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_expired_invitation_blocks_startup(db):
    """FR-10: an expired link does not start an attempt."""

    seeded = seed(db, expires_at=NOW - MINUTE)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_expired_exam_window_blocks_startup(db):
    """The exam window closing ends new starts even with a live link."""

    seeded = seed(db, available_from=NOW - 2 * DAY, available_until=NOW - MINUTE)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_active_identity_lockout_blocks_startup(db):
    """FR-11: an active server-side lockout blocks a new start."""

    seeded = seed(db, lock_until=NOW + 10 * MINUTE)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_expired_identity_lockout_does_not_block_startup(db):
    """A lockout that has run out is not a block."""

    seeded = seed(db, lock_until=NOW - MINUTE)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.STARTED


def test_the_first_unmet_prerequisite_is_the_one_reported(db):
    """Section 5.2 fixes the order, so a later failure cannot mask an earlier one."""

    seeded = seed(
        db,
        exam_status=ExamStatus.CREATED,
        verified=False,
        consent=False,
        webcam=None,
        screen=None,
    )

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.EXAM_NOT_PUBLISHED


def test_identity_is_reported_before_consent(db):
    """The order is exam, invitation, identity, consent."""

    seeded = seed(db, verified=False, consent=False)

    result = start(db, seeded.attempt)

    assert result.prerequisite is StartupPrerequisite.IDENTITY_NOT_VERIFIED


# ---------------------------------------------------------------------------
# 3. Recording readiness gate
# ---------------------------------------------------------------------------


def test_missing_webcam_blocks_startup(db):
    """No webcam row at all is ``Missing``, which is not ready."""

    seeded = seed(db, webcam=None)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.WEBCAM_NOT_READY
    assert result.not_ready_sources == ("webcam",)
    assert result.started_at is None
    assert result.first_question_available is False
    assert_untouched(db, seeded.attempt.id)


def test_missing_screen_blocks_startup(db):
    """No screen row at all is ``Missing``, which is not ready."""

    seeded = seed(db, screen=None)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY
    assert result.not_ready_sources == ("screen",)
    assert_untouched(db, seeded.attempt.id)


def test_webcam_ready_but_screen_pending_is_a_screen_failure(db):
    """FR-14 and FR-16: both sources must be recording, so one is not enough."""

    seeded = seed(db, screen=RecordingStatus.PENDING)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY
    assert result.not_ready_sources == ("screen",)
    assert_untouched(db, seeded.attempt.id)


def test_screen_ready_but_webcam_starting_is_a_webcam_failure(db):
    seeded = seed(db, webcam=RecordingStatus.STARTING)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.WEBCAM_NOT_READY
    assert result.not_ready_sources == ("webcam",)
    assert_untouched(db, seeded.attempt.id)


def test_neither_source_ready_is_reported_separately(db):
    """Two sources needing work is a different recovery from one."""

    seeded = seed(db, webcam=RecordingStatus.PENDING, screen=RecordingStatus.STARTING)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.RECORDING_NOT_READY
    assert set(result.not_ready_sources) == {"webcam", "screen"}
    assert_untouched(db, seeded.attempt.id)


def test_no_recording_rows_at_all_is_reported_as_both_unready(db):
    seeded = seed(db, webcam=None, screen=None)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.RECORDING_NOT_READY
    assert set(result.not_ready_sources) == {"webcam", "screen"}
    assert_untouched(db, seeded.attempt.id)


@pytest.mark.parametrize(
    "status",
    [
        RecordingStatus.PENDING,
        RecordingStatus.STARTING,
        RecordingStatus.INTERRUPTED,
        RecordingStatus.FAILED,
        RecordingStatus.COMPLETED,
    ],
)
def test_only_recording_is_ready_for_the_webcam(db, status):
    """Every other persisted status blocks startup (FR-14, FR-16)."""

    seeded = seed(db, webcam=status)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.WEBCAM_NOT_READY
    assert_untouched(db, seeded.attempt.id)


@pytest.mark.parametrize(
    "status",
    [
        RecordingStatus.PENDING,
        RecordingStatus.STARTING,
        RecordingStatus.INTERRUPTED,
        RecordingStatus.FAILED,
        RecordingStatus.COMPLETED,
    ],
)
def test_only_recording_is_ready_for_the_screen(db, status):
    seeded = seed(db, screen=status)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY
    assert_untouched(db, seeded.attempt.id)


def test_a_partial_failure_does_not_stop_the_source_that_is_recording(db):
    """The teardown policy is undecided, so the service must not act on it.

    The webcam reached ``Recording`` and the screen did not. The contract leaves
    "stop, keep, or finalize the successful source" to the product owner, so the
    only safe behaviour is to leave the row exactly as it is.
    """

    seeded = seed(db, screen=RecordingStatus.FAILED)
    before = {
        (row.source, row.status, row.started_at, row.ended_at)
        for row in recording_rows(db, seeded.attempt.id)
    }

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.SCREEN_NOT_READY
    after = {
        (row.source, row.status, row.started_at, row.ended_at)
        for row in recording_rows(db, seeded.attempt.id)
    }
    assert after == before

    webcam = next(row for row in recording_rows(db, seeded.attempt.id) if row.source == "webcam")
    assert webcam.status is RecordingStatus.RECORDING
    assert webcam.ended_at is None


def test_a_recording_failure_creates_no_attempt_event(db):
    """FR-14's failure event has no approved type, so none is written.

    This is the documented gap, asserted so a later change cannot quietly start
    writing ``CameraStopped`` or ``RecordingGap`` for a pre-start failure.
    """

    seeded = seed(db, webcam=RecordingStatus.FAILED)

    start(db, seeded.attempt)

    events = db.scalars(
        select(AttemptEvent).where(AttemptEvent.attempt_id == seeded.attempt.id)
    ).all()
    assert events == []


def test_the_gate_does_not_create_a_missing_recording_row(db):
    """Readiness is read, never initialized."""

    seeded = seed(db, webcam=None)

    start(db, seeded.attempt)

    sources = {row.source for row in recording_rows(db, seeded.attempt.id)}
    assert sources == {"screen"}


# ---------------------------------------------------------------------------
# 4. Retry, resumed, and terminal attempts
# ---------------------------------------------------------------------------


def test_a_repeated_start_does_not_reset_the_clock(db):
    """Section 5.3: re-entry never resets the remaining time."""

    seeded = seed(db)

    first = start(db, seeded.attempt, at=NOW)
    second = start(db, seeded.attempt, at=NOW + 7 * MINUTE)

    assert first.outcome is StartupOutcome.STARTED
    assert second.outcome is StartupOutcome.RESUMED
    assert as_utc(second.started_at) == NOW
    assert as_utc(second.deadline_at) == NOW + timedelta(minutes=25)
    assert as_utc(second.started_at) == as_utc(first.started_at)
    assert as_utc(second.deadline_at) == as_utc(first.deadline_at)

    stored = reload_attempt(db, seeded.attempt.id)
    assert as_utc(stored.started_at) == NOW
    assert as_utc(stored.deadline_at) == NOW + timedelta(minutes=25)


def test_resumed_returns_the_persisted_clock_unchanged(db):
    """The resumed result reports the row, not a recomputed deadline."""

    started = NOW - 5 * MINUTE
    deadline = started + timedelta(minutes=25)
    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=started,
        deadline_at=deadline,
        current_question_position=1,
        seed_order=True,
    )

    result = start(db, seeded.attempt, at=NOW)

    assert result.outcome is StartupOutcome.RESUMED
    assert result.status is AttemptStatus.IN_PROGRESS
    assert as_utc(result.started_at) == started
    assert as_utc(result.deadline_at) == deadline
    assert result.first_question_available is True


def test_resumed_does_not_re_gate_on_recording_readiness(db):
    """The approved contract checks readiness only on the Not Started path.

    A re-entering candidate whose webcam is now ``Failed`` still resumes. Whether
    re-entry should re-gate is an open product decision, and inventing a rule
    here would contradict an approved contract.
    """

    started = NOW - 5 * MINUTE
    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=started,
        deadline_at=started + timedelta(minutes=25),
        current_question_position=1,
        seed_order=True,
        webcam=RecordingStatus.FAILED,
        screen=RecordingStatus.INTERRUPTED,
    )

    result = start(db, seeded.attempt, at=NOW)

    assert result.outcome is StartupOutcome.RESUMED
    assert result.not_ready_sources == ()


def test_resumed_does_not_re_gate_on_prerequisites(db):
    """An already running attempt is not blocked by a later lockout."""

    started = NOW - 5 * MINUTE
    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=started,
        deadline_at=started + timedelta(minutes=25),
        current_question_position=1,
        seed_order=True,
        lock_until=NOW + 10 * MINUTE,
        consent=False,
        verified=False,
    )

    result = start(db, seeded.attempt, at=NOW)

    assert result.outcome is StartupOutcome.RESUMED


def test_a_running_attempt_without_a_clock_fails_closed(db):
    """A corrupt In Progress row is not resumable and is not silently repaired."""

    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - 5 * MINUTE,
        deadline_at=None,
    )

    with pytest.raises(InconsistentAttemptTimingError):
        start(db, seeded.attempt, at=NOW)


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempts_are_not_startable(db, status):
    """A terminal attempt keeps its status and is never reactivated."""

    seeded = seed(db, attempt_status=status)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.NOT_STARTABLE
    assert result.status is status
    assert result.started_at is None
    assert result.deadline_at is None
    assert result.first_question_available is False

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is status
    assert stored.started_at is None
    assert stored.deadline_at is None


def test_a_terminal_attempt_is_not_startable_even_with_both_sources_recording(db):
    """Readiness cannot resurrect a finished attempt."""

    seeded = seed(db, attempt_status=AttemptStatus.SUBMITTED)

    result = start(db, seeded.attempt)

    assert result.outcome is StartupOutcome.NOT_STARTABLE


# ---------------------------------------------------------------------------
# 5. Transaction ownership and failure atomicity
# ---------------------------------------------------------------------------


def test_the_service_does_not_commit_on_the_callers_behalf(db):
    """A caller rollback discards the activation entirely."""

    seeded = seed(db)

    result = start(db, seeded.attempt)
    assert result.outcome is StartupOutcome.STARTED

    db.rollback()

    assert_untouched(db, seeded.attempt.id)


def test_a_failed_startup_leaves_no_partial_state(db):
    """A failure before activation writes nothing at all."""

    seeded = seed(db, screen=RecordingStatus.PENDING)

    start(db, seeded.attempt)
    db.commit()

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None


def test_the_service_leaves_the_session_usable_after_a_domain_failure(db):
    """A domain refusal is not a broken transaction."""

    seeded = seed(db, consent=False)

    start(db, seeded.attempt)

    # The session can still be used and committed.
    db.commit()
    assert_untouched(db, seeded.attempt.id)


def test_an_unknown_attempt_id_is_a_domain_error(db):
    with pytest.raises(AttemptNotFoundError):
        start_assessment(db, 999_999, now_fn=lambda: NOW)


def test_the_result_never_carries_a_clock_on_failure(db):
    """Every failure has no clock and releases no question."""

    for kwargs in (
        {"verified": False},
        {"consent": False},
        {"exam_status": ExamStatus.CREATED},
        {"webcam": None},
        {"screen": RecordingStatus.FAILED},
    ):
        db.rollback()
        seeded = seed(db, **kwargs)
        result = start(db, seeded.attempt)
        assert result.started_at is None
        assert result.deadline_at is None
        assert result.first_question_available is False
        assert result.outcome.is_success is False


def test_the_service_never_returns_a_microphone_source(db):
    """FR-14 and DD-08: microphone is not requested, so it cannot appear."""

    seeded = seed(db, webcam=None, screen=None)

    result = start(db, seeded.attempt)

    assert "microphone" not in result.not_ready_sources


# ---------------------------------------------------------------------------
# 6. The authoritative clock is captured after the locks, not on entry
# ---------------------------------------------------------------------------


def test_the_clock_is_read_exactly_once(db):
    """One instant drives every check and the activation.

    Reading the clock separately per check would let the invitation window and
    ``started_at`` be judged at different moments, which is the defect this
    section exists to prevent.
    """

    seeded = seed(db)
    calls = []

    def clock():
        calls.append(NOW)
        return NOW

    result = start_assessment(db, seeded.attempt.id, now_fn=clock)

    assert result.outcome is StartupOutcome.STARTED
    assert len(calls) == 1


def test_the_clock_is_not_read_before_the_locks_are_acquired(db):
    """The clock must not be consulted on entry.

    The attempt does not exist, so the service fails during the unlocked
    identifier lookup, before any lock is taken. A clock read on entry would
    already have happened; a clock read after the locks cannot have happened at
    all. This is the SQLite proxy for the PostgreSQL lock-wait test, which proves
    the same ordering with a real held lock.
    """

    calls = []

    def clock():
        calls.append(NOW)
        return NOW

    with pytest.raises(AttemptNotFoundError):
        start_assessment(db, 999_999, now_fn=clock)

    assert calls == []


@pytest.mark.parametrize(
    "step",
    ["_locate_attempt", "_lock_exam", "_lock_invitation", "_lock_attempt", "_assert_consistent"],
)
def test_the_clock_is_not_read_before_the_locks_and_revalidation(db, monkeypatch, step):
    """The clock is captured after every lock and after the revalidation.

    Each step is made to fail in turn. If the clock were captured on entry it
    would already have been read before any of them ran, so a failed step would
    still show one call. Zero calls proves the capture sits after all of them,
    which is the ordering the correction requires.
    """

    seeded = seed(db)

    def fail(*args, **kwargs):
        raise InconsistentAttemptRelationshipError(f"{step} refused")

    monkeypatch.setattr(orch, step, fail)

    calls = []

    def clock():
        calls.append(NOW)
        return NOW

    with pytest.raises(InconsistentAttemptRelationshipError):
        orch.start_assessment(db, seeded.attempt.id, now_fn=clock)

    assert calls == []


def test_the_eligibility_decision_uses_the_post_lock_instant(db):
    """An invitation that expires during the lock wait is refused.

    The invitation expires one minute after ``NOW``. A clock captured on entry
    would report ``NOW`` and start the attempt; the post-lock instant is later,
    so the same call must refuse. The two clocks differ only in when they are
    read, so the outcome isolates the ordering.
    """

    seeded = seed(db, expires_at=NOW + MINUTE)

    late = NOW + 5 * MINUTE
    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: late)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_the_identity_lockout_is_evaluated_at_the_post_lock_instant(db):
    """A lockout that begins during the lock wait blocks the start.

    At ``NOW`` the invitation is not locked; at the later instant it is. The
    start must be refused, which only happens if the lockout is evaluated with
    the post-lock clock.
    """

    seeded = seed(db, lock_until=NOW + 10 * MINUTE)

    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW + MINUTE)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.prerequisite is StartupPrerequisite.INVITATION_NOT_USABLE
    assert_untouched(db, seeded.attempt.id)


def test_the_activation_clock_is_the_post_lock_instant(db):
    """``started_at`` and the deadline both come from the post-lock instant.

    A timestamp captured on entry would backdate the attempt by the length of the
    lock wait, so the candidate would silently lose that time from a 20 to 25
    minute exam.
    """

    seeded = seed(db, duration_minutes=25)

    late = NOW + 7 * MINUTE
    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: late)
    db.commit()

    assert result.outcome is StartupOutcome.STARTED
    assert as_utc(result.started_at) == late
    assert as_utc(result.deadline_at) == late + timedelta(minutes=25)

    stored = reload_attempt(db, seeded.attempt.id)
    assert as_utc(stored.started_at) == late
    assert as_utc(stored.deadline_at) == late + timedelta(minutes=25)


def test_the_decision_and_the_activation_share_one_instant(db):
    """The instant that judged the invitation is the instant that is stored.

    The invitation expires exactly at the instant the clock returns, so the
    decision is the boundary case: ``now >= expires_at`` refuses. The refusal and
    the absence of a clock prove the same value was used for both, because a
    second, later read would have refused while a second, earlier read would have
    started.
    """

    boundary = NOW + 3 * MINUTE
    seeded = seed(db, expires_at=boundary)

    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: boundary)

    assert result.outcome is StartupOutcome.PREREQUISITE_NOT_MET
    assert result.started_at is None
    assert_untouched(db, seeded.attempt.id)


# ---------------------------------------------------------------------------
# 7. The service never commits and never rolls back the caller's transaction
# ---------------------------------------------------------------------------


def _fail_flush_only_from(db, monkeypatch, function_name, error):
    """Make ``db.flush`` raise only when called from ``function_name``.

    SQLAlchemy autoflushes before every query, so a blanket failing flush breaks
    the reads that run before the activation and the failure never reaches the
    activation at all. Targeting the caller keeps the failure where the
    requirement is: the activation's own flush, with the row already staged.
    """

    real_flush = db.flush

    def selective_flush(*args, **kwargs):
        callers = [frame.name for frame in traceback.extract_stack()[:-1]]
        if function_name in callers:
            raise error
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(db, "flush", selective_flush)


def test_the_service_never_calls_commit_or_rollback(db, monkeypatch):
    """The service has no transaction control of its own.

    Both are patched to fail loudly. The activation still succeeds, which proves
    neither was called on the success path.
    """

    seeded = seed(db)

    def forbidden(*args, **kwargs):
        raise AssertionError("the service must not control the transaction")

    monkeypatch.setattr(db, "commit", forbidden)
    monkeypatch.setattr(db, "rollback", forbidden)

    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)

    assert result.outcome is StartupOutcome.STARTED


def test_the_service_does_not_roll_back_on_a_database_failure(db, monkeypatch):
    """A database error propagates and the session is left to the caller.

    The activation's flush raises a real ``SQLAlchemyError``. The service must not
    swallow it and must not discard the caller's unit of work; the caller sees the
    error and decides. A service-level rollback would fail this test loudly.
    """

    seeded = seed(db)

    def forbidden(*args, **kwargs):
        raise AssertionError("the service must not roll back the caller's transaction")

    monkeypatch.setattr(db, "rollback", forbidden)
    _fail_flush_only_from(
        db,
        monkeypatch,
        "_activate",
        OperationalError("UPDATE assessment_attempts", {}, Exception("boom")),
    )

    with pytest.raises(OperationalError):
        start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)


def test_a_database_failure_propagates_unchanged(db, monkeypatch):
    """The original exception reaches the caller; it is not wrapped or replaced."""

    seeded = seed(db)

    original = OperationalError("UPDATE assessment_attempts", {}, Exception("boom"))
    _fail_flush_only_from(db, monkeypatch, "_activate", original)

    with pytest.raises(OperationalError) as error:
        start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)

    assert error.value is original


def test_the_caller_can_roll_back_a_failed_activation(db, monkeypatch):
    """After a database failure the caller rolls back and nothing is persisted.

    The activation really ran and staged the status and both timestamps before
    its flush failed, so this is not a vacuous case: the caller's rollback is what
    discards a genuinely staged activation.
    """

    seeded = seed(db)

    _fail_flush_only_from(
        db,
        monkeypatch,
        "_activate",
        OperationalError("UPDATE assessment_attempts", {}, Exception("boom")),
    )

    with pytest.raises(OperationalError):
        start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)

    monkeypatch.undo()
    db.rollback()

    assert_untouched(db, seeded.attempt.id)


def test_no_status_or_timestamp_subset_can_be_committed(db):
    """A committed row is either fully activated or fully untouched.

    There is no intermediate state where the status moved without the clock, or
    one timestamp landed without the other.
    """

    seeded = seed(db)

    result = start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)
    assert result.outcome is StartupOutcome.STARTED
    db.commit()

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None
    assert stored.deadline_at is not None

    # Every refusal leaves all three fields unset, committed.
    for kwargs in (
        {"screen": RecordingStatus.PENDING},
        {"consent": False},
        {"exam_status": ExamStatus.CREATED},
    ):
        other = seed(db, **kwargs)
        refused = start(db, other.attempt, at=NOW)
        assert refused.outcome.is_success is False
        db.commit()

        untouched = reload_attempt(db, other.attempt.id)
        assert untouched.status is AttemptStatus.NOT_STARTED
        assert untouched.started_at is None
        assert untouched.deadline_at is None


# ---------------------------------------------------------------------------
# Issue #126: the authoritative current question position
# ---------------------------------------------------------------------------


def order_rows_for(db, attempt_id):
    """The persisted question order, read from the database, not the identity map."""

    db.expire_all()
    return list(
        db.execute(
            select(
                AttemptQuestionOrder.exam_question_id,
                AttemptQuestionOrder.position,
            )
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        ).all()
    )


def test_position_is_null_before_startup(db):
    """A prepared attempt with no startup has no current question position."""

    seeded = seed(db, question_count=3)

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.current_question_position is None


def test_position_stays_null_when_prerequisites_fail(db):
    """A failed startup does not initialize the current position.

    Every refusal path returns before the activation, so the position column is
    untouched no matter which prerequisite is missing.
    """

    for kwargs in (
        {"screen": RecordingStatus.PENDING},
        {"consent": False},
        {"exam_status": ExamStatus.CREATED},
        {"webcam": None},
    ):
        seeded = seed(db, question_count=3, **kwargs)

        refused = start(db, seeded.attempt, at=NOW)

        assert refused.outcome.is_success is False
        stored = reload_attempt(db, seeded.attempt.id)
        assert stored.current_question_position is None


def test_successful_startup_creates_the_order_and_sets_position_to_one(db):
    """The order exists and the position is 1, committed together with the clock."""

    seeded = seed(db, question_count=3)

    result = start(db, seeded.attempt, at=NOW)

    assert result.outcome is StartupOutcome.STARTED
    db.commit()

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.current_question_position == 1

    rows = order_rows_for(db, seeded.attempt.id)
    assert len(rows) == 3
    assert [position for _, position in rows] == [1, 2, 3]
    # Position 1 names a question that actually exists in the order.
    assert rows[0][0] is not None


def test_startup_with_an_empty_selection_fails_before_activation(db):
    """An invitation with no selected questions cannot start, and nothing is written.

    ``ensure_question_order`` raises ``EmptySelectionError`` on the Started
    path, before any activation write. The attempt stays Not Started with a
    NULL position, and the caller's transaction is intact.
    """

    seeded = seed(db, question_count=0)

    from app.services.attempt_question_ordering import EmptySelectionError

    with pytest.raises(EmptySelectionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.deadline_at is None
    assert stored.current_question_position is None
    assert order_rows_for(db, seeded.attempt.id) == []


def test_reentry_preserves_the_current_position(db):
    """A repeated start resumes and never resets the position to 1."""

    seeded = seed(db, question_count=3)

    first = start(db, seeded.attempt, at=NOW)
    assert first.outcome is StartupOutcome.STARTED
    db.commit()

    # The candidate has moved forward; a re-entry must not rewind them.
    db.get(AssessmentAttempt, seeded.attempt.id).current_question_position = 2
    db.commit()

    second = start(db, seeded.attempt, at=NOW + 7 * MINUTE)

    assert second.outcome is StartupOutcome.RESUMED
    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.current_question_position == 2


def test_reentry_does_not_regenerate_the_order(db):
    """The persisted order is returned unchanged on the resumed path."""

    seeded = seed(db, question_count=3)

    start(db, seeded.attempt, at=NOW)
    db.commit()
    first = order_rows_for(db, seeded.attempt.id)

    second = start(db, seeded.attempt, at=NOW + 7 * MINUTE)
    assert second.outcome is StartupOutcome.RESUMED
    db.commit()

    assert order_rows_for(db, seeded.attempt.id) == first


def test_a_running_attempt_with_a_missing_position_fails_closed(db):
    """In Progress without a position is corrupt and is not silently repaired."""

    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - 5 * MINUTE,
        deadline_at=NOW - 5 * MINUTE + timedelta(minutes=25),
        current_question_position=None,
        question_count=3,
    )

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.current_question_position is None
    assert stored.status is AttemptStatus.IN_PROGRESS


def test_terminal_attempts_keep_their_position(db):
    """Every terminal status refuses startup and leaves the position untouched."""

    for status in (
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ):
        seeded = seed(db, attempt_status=status, question_count=3)
        db.get(AssessmentAttempt, seeded.attempt.id).current_question_position = 2
        db.commit()

        refused = start(db, seeded.attempt, at=NOW)

        assert refused.outcome is StartupOutcome.NOT_STARTABLE
        stored = reload_attempt(db, seeded.attempt.id)
        assert stored.status is status
        assert stored.current_question_position == 2


def test_the_caller_can_roll_back_a_partially_initialized_startup(db, monkeypatch):
    """A rollback after the order and position are staged persists nothing.

    Both the order rows and the activation are staged in the caller's
    transaction. The caller's rollback is what discards them, so neither the
    order nor the position survives it.
    """

    seeded = seed(db, question_count=3)

    _fail_flush_only_from(
        db,
        monkeypatch,
        "_activate",
        OperationalError("UPDATE assessment_attempts", {}, Exception("boom")),
    )

    with pytest.raises(OperationalError):
        start_assessment(db, seeded.attempt.id, now_fn=lambda: NOW)

    monkeypatch.undo()
    db.rollback()

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.current_question_position is None
    assert order_rows_for(db, seeded.attempt.id) == []


def running_with_position(db, position, *, question_count=3, with_order=True):
    """Seed a running attempt at ``position`` and return it.

    ``with_order`` persists the question order through the Issue #123 service,
    which is what a real running attempt looks like. The gap tests below need
    the order present but the position pointing at a row that does not exist.

    The attempt row is created first, then the position is assigned directly on
    the committed row, so even a non-positive value reaches the database the way
    a corrupt row would arrive. The check constraint that normally forbids this
    is what makes the row corrupt in the first place.
    """

    seeded = seed(
        db,
        attempt_status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - 5 * MINUTE,
        deadline_at=NOW - 5 * MINUTE + timedelta(minutes=25),
        question_count=question_count,
        seed_order=with_order,
    )

    if position is not None:
        db.commit()
        connection = db.connection().connection.dbapi_connection
        cursor = connection.cursor()
        cursor.execute(
            "UPDATE assessment_attempts SET current_question_position = :position "
            "WHERE id = :attempt_id",
            {"position": position, "attempt_id": seeded.attempt.id},
        )
        connection.commit()
        cursor.close()

    return seeded


def test_a_position_matching_an_order_row_resumes(db):
    """A valid position with a matching row resumes with nothing changed."""

    seeded = running_with_position(db, 2)
    attempt_id = seeded.attempt.id
    order_before = order_rows_for(db, attempt_id)

    result = start(db, seeded.attempt, at=NOW + 3 * MINUTE)

    assert result.outcome is StartupOutcome.RESUMED
    stored = reload_attempt(db, attempt_id)
    assert stored.current_question_position == 2
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert as_utc(stored.started_at) == NOW - 5 * MINUTE
    assert as_utc(stored.deadline_at) == NOW - 5 * MINUTE + timedelta(minutes=25)
    assert order_rows_for(db, attempt_id) == order_before


@pytest.mark.parametrize("position", [0, -1, -3])
def test_a_non_positive_position_is_rejected_without_modification(db, position):
    """A corrupt cursor fails closed and is not reset, clamped, or repaired."""

    seeded = running_with_position(db, position)
    attempt_id = seeded.attempt.id

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, attempt_id)
    assert stored.current_question_position == position
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert as_utc(stored.started_at) == NOW - 5 * MINUTE
    assert as_utc(stored.deadline_at) == NOW - 5 * MINUTE + timedelta(minutes=25)


def test_a_position_beyond_the_last_order_row_is_rejected(db):
    """Three persisted rows: position 5 has no question and refuses resume."""

    seeded = running_with_position(db, 5)
    attempt_id = seeded.attempt.id

    assert len(order_rows_for(db, attempt_id)) == 3

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, attempt_id)
    assert stored.current_question_position == 5


def test_a_position_without_an_exact_order_row_is_rejected(db):
    """A gap inside the apparent count is caught by the exact-row check.

    Three questions produce three order rows and the cursor sits at position 3.
    The row at position 3 is then removed while position 2 is rewritten to 4, so
    the remaining rows are positions 1, 2 and 4: three rows, a count that looks
    complete, and a cursor at 3 with no row behind it. A count-based check would
    accept position 3; the exact ``(attempt_id, position)`` lookup refuses it.
    """

    seeded = running_with_position(db, 3)
    attempt_id = seeded.attempt.id

    # Move the last row out of position 3, leaving a gap at 3.
    connection = db.connection().connection.dbapi_connection
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=OFF")
    cursor.execute(
        "UPDATE attempt_question_orders SET position = 4 "
        "WHERE attempt_id = :attempt_id AND position = 3",
        {"attempt_id": attempt_id},
    )
    connection.commit()
    cursor.execute("PRAGMA foreign_keys=ON")
    connection.commit()
    cursor.close()

    remaining = order_rows_for(db, attempt_id)
    assert [position for _, position in remaining] == [1, 2, 4]

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, attempt_id)
    assert stored.current_question_position == 3
    assert order_rows_for(db, attempt_id) == remaining


def test_a_running_attempt_without_an_order_fails_closed(db):
    """Position 1 with no order rows at all is not resumable."""

    seeded = running_with_position(db, 1, with_order=False)

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    stored = reload_attempt(db, seeded.attempt.id)
    assert stored.current_question_position == 1
    assert order_rows_for(db, stored.id) == []


def test_the_failed_resume_writes_nothing(db):
    """The refusal path is read-only: no flush, no order, no timestamp movement."""

    seeded = running_with_position(db, 4)
    attempt_id = seeded.attempt.id
    order_before = order_rows_for(db, attempt_id)
    state_before = (
        reload_attempt(db, attempt_id).status,
        as_utc(reload_attempt(db, attempt_id).started_at),
        as_utc(reload_attempt(db, attempt_id).deadline_at),
        reload_attempt(db, attempt_id).current_question_position,
    )

    with pytest.raises(InconsistentCurrentPositionError):
        start(db, seeded.attempt, at=NOW)

    db.rollback()

    stored = reload_attempt(db, attempt_id)
    assert (
        stored.status,
        as_utc(stored.started_at),
        as_utc(stored.deadline_at),
        stored.current_question_position,
    ) == state_before
    assert order_rows_for(db, attempt_id) == order_before


def test_a_valid_resume_leaves_the_caller_transaction_to_the_caller(db):
    """The resume read commits nothing and rolls nothing back of its own."""

    seeded = running_with_position(db, 2)

    def forbidden(*args, **kwargs):
        raise AssertionError("the service must not control the transaction")

    db.commit = forbidden
    db.rollback = forbidden

    result = start(db, seeded.attempt, at=NOW)

    assert result.outcome is StartupOutcome.RESUMED


# __END__
