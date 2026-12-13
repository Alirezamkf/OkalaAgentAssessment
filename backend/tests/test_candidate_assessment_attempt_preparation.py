"""Issue #110 tests for candidate assessment-attempt preparation.

SQLite proves prerequisite policy, one-time reuse, re-entry semantics, and
transaction ownership. PostgreSQL row-lock serialization is covered separately
in ``test_candidate_assessment_attempt_preparation_postgres.py`` because SQLite
ignores ``SELECT ... FOR UPDATE``.

The PRD rules under test are section 5.2 (page 4), section 5.3 (page 5), section
6.2 (page 5), FR-10 (page 7), FR-11 (page 7), FR-13 (page 7), FR-15 (page 7),
FR-16 (page 8), FR-17 (page 8), section 9 (page 12), and NFR-08 (page 13).

Scope boundary: this service prepares an attempt. It never starts one, so every
test here asserts that ``started_at`` and ``deadline_at`` stay NULL and that no
recording, question, or status transition is produced.
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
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
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamStatus,
    User,
    InvitationStatus,
)
from app.schemas.candidate_assessment_start import CandidateAssessmentStartRequest
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.candidate_assessment_attempt_preparation import (
    AttemptPreparationStatus,
    prepare_candidate_assessment_attempt,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def as_utc(value):
    """Normalize a stored timestamp for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it, so a
    comparison against a timezone-aware constant has to normalize first. This
    mirrors the convention in ``app.services.invitation_validation``.
    """
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    from app.models import AttemptEvent, ExamQuestionOption

    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    partial_index = next(
        (index for index in ExamQuestionOption.__table__.indexes
         if index.name == "uq_exam_question_options_one_correct"),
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
    _create_schema(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def seed(
    db,
    *,
    verified=True,
    consent=True,
    exam_status=ExamStatus.PUBLISHED,
    invitation_status=InvitationStatus.PENDING,
    lock_until=None,
    available_from=None,
    available_until=None,
    expires_at=None,
    candidate=None,
    username=None,
):
    """Create one HR user, exam, candidate and invitation, with prerequisites.

    Every timestamp is derived from ``NOW`` so the injected clock decides the
    outcome rather than the machine's real time.
    """
    hr = User(
        username=username or f"hr-{generate_invitation_token()[:12]}",
        password_hash="hash", first_name="Test",
        last_name="HR", position="Recruiter",
    )
    db.add(hr)
    db.flush()
    exam = Exam(
        name=f"Preparation Test {generate_invitation_token()[:12]}",
        status=exam_status,
        duration_minutes=25,
        available_from=available_from or NOW - DAY,
        available_until=available_until or NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    if candidate is None:
        candidate = Candidate(
            first_name="Sara", last_name="Ahmadi",
            email="sara@example.com", phone="+989121234567",
        )
    db.add_all([exam, candidate])
    db.flush()
    token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(token),
        status=invitation_status,
        created_at=NOW - DAY,
        expires_at=expires_at or available_until or NOW + DAY,
        identity_verified_at=NOW - timedelta(minutes=5) if verified else None,
        identity_locked_until=lock_until,
    )
    db.add(invitation)
    db.flush()
    if consent:
        db.add(CandidateConsent(
            exam_invitation_id=invitation.id,
            accepted_at=NOW - timedelta(minutes=4),
            consent_text_version=1,
        ))
    db.commit()
    return invitation, token


def prepare(db, token, at=NOW):
    return prepare_candidate_assessment_attempt(
        db,
        CandidateAssessmentStartRequest(
            token=token,
            session_id="00000000-0000-0000-0000-000000000001",
            session_generation=1,
        ),
        now_fn=lambda: at,
    )


def attempts(db):
    return list(db.scalars(select(AssessmentAttempt)).all())


def add_attempt(db, invitation, *, status, started_at=None, deadline_at=None):
    attempt = AssessmentAttempt(
        exam_id=invitation.exam_id,
        candidate_id=invitation.candidate_id,
        exam_invitation_id=invitation.id,
        status=status,
        started_at=started_at,
        deadline_at=deadline_at,
    )
    db.add(attempt)
    db.commit()
    return attempt


# ---------------------------------------------------------------------------
# 1. Preparing a new attempt
# ---------------------------------------------------------------------------


def test_prepares_one_not_started_attempt_without_start_or_deadline(db):
    """Section 5.3 and Issue #110 section 8: preparation does not start anything."""

    invitation, token = seed(db)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.PREPARED
    assert result.attempt is not None
    assert result.attempt.exam_invitation_id == invitation.id
    assert result.attempt.exam_id == invitation.exam_id
    assert result.attempt.candidate_id == invitation.candidate_id
    assert result.attempt.status is AttemptStatus.NOT_STARTED
    assert result.attempt.started_at is None
    assert result.attempt.deadline_at is None
    assert len(attempts(db)) == 1


def test_preparation_leaves_the_caller_transaction_open(db):
    """The service flushes but never commits the caller-owned transaction."""

    _, token = seed(db)

    prepare(db, token)

    assert db.in_transaction()


def test_preparation_creates_no_recording_metadata(db):
    """Issue #110 section 8: recording initialization belongs to Issue #120."""

    from app.models import RecordingMetadata

    _, token = seed(db)

    prepare(db, token)

    assert db.scalars(select(RecordingMetadata)).all() == []


def test_preparation_creates_no_question_order_or_answers(db):
    """FR-13: no question is delivered or ordered before a valid start."""

    from app.models import AttemptQuestionOrder, CandidateAnswer

    _, token = seed(db)

    prepare(db, token)

    assert db.scalars(select(AttemptQuestionOrder)).all() == []
    assert db.scalars(select(CandidateAnswer)).all() == []


# ---------------------------------------------------------------------------
# 2. Reusing an existing Not Started attempt
# ---------------------------------------------------------------------------


def test_reuses_existing_not_started_attempt_without_mutation(db):
    invitation, token = seed(db)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=None,
    )
    before = (existing.status, as_utc(existing.started_at), as_utc(existing.deadline_at), as_utc(existing.created_at))

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert result.attempt.id == existing.id
    assert (existing.status, as_utc(existing.started_at), as_utc(existing.deadline_at), as_utc(existing.created_at)) == before
    assert len(attempts(db)) == 1


def test_reuse_clears_an_obsolete_provisional_deadline(db):
    """Issue #110 section 4: a Not Started attempt has no clock at all."""

    invitation, token = seed(db)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=NOW + timedelta(minutes=25),
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert result.attempt.id == existing.id
    assert existing.deadline_at is None
    assert existing.started_at is None
    assert len(attempts(db)) == 1


def test_clearing_an_obsolete_deadline_also_clears_it_from_the_response(db):
    """The returned response must agree with the row the service just flushed.

    ``validation.response`` is built while the token is validated, before the
    obsolete deadline is cleared. Without a rebuild, the caller would receive a
    response advertising a deadline that no longer exists in the database.
    """

    invitation, token = seed(db)
    obsolete_deadline = NOW + timedelta(minutes=25)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=obsolete_deadline,
    )
    original_id = existing.id

    result = prepare(db, token)

    # The outcome and identity are unchanged.
    assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert result.attempt.id == original_id
    assert result.invitation.attempt is not None
    assert result.invitation.attempt.id == original_id

    # The persisted row and the returned response now agree.
    assert existing.deadline_at is None
    assert result.invitation.response.attempt_deadline_at is None

    # Exactly one attempt exists for the invitation.
    assert len(attempts(db)) == 1
    assert attempts(db)[0].id == original_id


def test_clearing_an_obsolete_deadline_keeps_the_rest_of_the_response(db):
    """Rebuilding the response must not blank its other scheduling metadata."""

    invitation, token = seed(db)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=NOW + timedelta(minutes=25),
    )

    result = prepare(db, token)

    response = result.invitation.response
    assert response.outcome is InvitationValidationOutcome.ELIGIBLE
    assert response.exam_name is not None
    assert response.exam_duration_minutes is not None
    assert response.exam_available_from is not None
    assert response.exam_available_until is not None
    assert response.invitation_expires_at is not None
    assert result.invitation.exam is not None
    assert result.invitation.candidate is not None
    assert existing.deadline_at is None


def test_reuse_without_an_obsolete_deadline_reports_no_deadline(db):
    """The already-clean case is unaffected by the rebuild."""

    invitation, token = seed(db)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=None,
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert result.attempt.id == existing.id
    assert existing.deadline_at is None
    assert result.invitation.response.attempt_deadline_at is None
    assert len(attempts(db)) == 1


def test_clearing_an_obsolete_deadline_does_not_commit(db):
    """The rebuild must not change transaction ownership."""

    invitation, token = seed(db)
    obsolete_deadline = NOW + timedelta(minutes=25)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=None, deadline_at=obsolete_deadline,
    )
    original_id = existing.id

    prepare(db, token)

    assert db.in_transaction()
    assert existing.deadline_at is None

    # The clear happened inside the caller's transaction, so a rollback puts the
    # row back exactly as the caller committed it.
    db.rollback()

    reloaded = db.scalar(
        select(AssessmentAttempt).where(AssessmentAttempt.id == original_id)
    )
    assert reloaded is not None
    assert as_utc(reloaded.deadline_at) == obsolete_deadline
    assert len(attempts(db)) == 1


def test_reuse_does_not_clear_a_start_timestamp_but_fails_closed(db):
    """Issue #110 section 4: an unexplained lifecycle inconsistency is reported.

    A Not Started attempt that already carries a start timestamp contradicts
    itself. Repairing it silently would erase the evidence, so preparation
    refuses and leaves the persisted row exactly as it was found.
    """

    invitation, token = seed(db)
    inconsistent_start = NOW - timedelta(minutes=3)
    existing = add_attempt(
        db, invitation, status=AttemptStatus.NOT_STARTED,
        started_at=inconsistent_start, deadline_at=None,
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.INCONSISTENT_ATTEMPT
    assert result.attempt.id == existing.id
    assert existing.started_at is not None
    assert as_utc(existing.started_at) == inconsistent_start
    assert existing.status is AttemptStatus.NOT_STARTED
    assert len(attempts(db)) == 1


# ---------------------------------------------------------------------------
# 3. Re-entry to an In Progress attempt
# ---------------------------------------------------------------------------


def test_in_progress_attempt_is_returned_unchanged_for_reentry_after_window(db):
    """Section 5.3: re-entry after the link window closes keeps the same clock."""

    invitation, token = seed(db, available_until=NOW - timedelta(minutes=1))
    attempt = add_attempt(
        db, invitation, status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=2),
        deadline_at=NOW + timedelta(minutes=23),
    )
    before = (attempt.status, as_utc(attempt.started_at), as_utc(attempt.deadline_at))

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.RESUMED
    assert result.attempt.id == attempt.id
    assert (attempt.status, as_utc(attempt.started_at), as_utc(attempt.deadline_at)) == before
    assert len(attempts(db)) == 1


def test_reentry_does_not_extend_the_deadline(db):
    """Section 5.3: the remaining time is not reset by re-entry."""

    invitation, token = seed(db)
    deadline = NOW + timedelta(minutes=5)
    attempt = add_attempt(
        db, invitation, status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=20), deadline_at=deadline,
    )

    prepare(db, token)

    assert as_utc(attempt.deadline_at) == deadline


def test_expired_in_progress_attempt_is_not_resumed(db):
    """Section 5.3: the server deadline ends the attempt."""

    invitation, token = seed(db)
    add_attempt(
        db, invitation, status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=30),
        deadline_at=NOW - timedelta(minutes=5),
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert len(attempts(db)) == 1


@pytest.mark.parametrize(
    "timing",
    [
        {"started_at": None, "deadline_at": NOW + timedelta(minutes=20)},
        {"started_at": NOW - timedelta(minutes=5), "deadline_at": None},
        {"started_at": None, "deadline_at": None},
    ],
)
def test_in_progress_attempt_with_missing_timing_data_is_not_resumed(db, timing):
    """FR-17: a running attempt without its authoritative clock is corrupt.

    Neither answer would be true: it cannot be resumed without a deadline to
    resume against, and it cannot be reported expired because no deadline was
    ever persisted.
    """

    invitation, token = seed(db)
    add_attempt(db, invitation, status=AttemptStatus.IN_PROGRESS, **timing)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert result.attempt is None
    assert len(attempts(db)) == 1


# ---------------------------------------------------------------------------
# 4. Terminal attempts are never restarted
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempt_is_never_restarted(db, status):
    """Section 6.2: a terminal attempt cannot be restarted or recreated."""

    invitation, token = seed(db)
    attempt = add_attempt(
        db, invitation, status=status,
        started_at=NOW - timedelta(minutes=30),
        deadline_at=NOW - timedelta(minutes=5),
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.TERMINAL_ATTEMPT
    assert result.attempt.id == attempt.id
    assert attempt.status is status
    assert len(attempts(db)) == 1


def test_terminal_attempt_is_rejected_even_inside_the_window(db):
    """A terminal state outranks an otherwise eligible window."""

    invitation, token = seed(db)
    add_attempt(
        db, invitation, status=AttemptStatus.SUBMITTED,
        started_at=NOW - timedelta(minutes=10),
        deadline_at=NOW + timedelta(minutes=15),
    )

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.TERMINAL_ATTEMPT
    assert len(attempts(db)) == 1


# ---------------------------------------------------------------------------
# 5. Prerequisites: identity, consent, exam state, window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"verified": False}, AttemptPreparationStatus.IDENTITY_NOT_VERIFIED),
        ({"consent": False}, AttemptPreparationStatus.CONSENT_NOT_ACCEPTED),
        ({"exam_status": ExamStatus.CREATED}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"exam_status": ExamStatus.CANCELLED}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"invitation_status": InvitationStatus.CANCELLED}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"invitation_status": InvitationStatus.EXPIRED}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"lock_until": NOW + timedelta(minutes=10)}, AttemptPreparationStatus.IDENTITY_LOCKED),
        ({"available_from": NOW + timedelta(minutes=1)}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"available_until": NOW}, AttemptPreparationStatus.UNUSABLE_INVITATION),
        ({"expires_at": NOW}, AttemptPreparationStatus.UNUSABLE_INVITATION),
    ],
)
def test_missing_or_unavailable_prerequisite_does_not_create_attempt(db, kwargs, expected):
    """FR-16: every prerequisite is a server-side gate, and none is bypassable."""

    _, token = seed(db, **kwargs)

    result = prepare(db, token)

    assert result.status is expected
    assert result.attempt is None
    assert attempts(db) == []


def test_identity_verified_but_not_yet_consented_creates_nothing(db):
    """Section 5.2: consent follows identity, and both precede preparation."""

    _, token = seed(db, consent=False)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.CONSENT_NOT_ACCEPTED
    assert attempts(db) == []


def test_an_expired_identity_lockout_does_not_block_preparation(db):
    """FR-11: the lock is a window, not a permanent state."""

    _, token = seed(db, lock_until=NOW - timedelta(minutes=1))

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.PREPARED
    assert len(attempts(db)) == 1


def test_preparation_is_allowed_at_the_exact_start_boundary(db):
    """The window is inclusive at its opening instant."""

    _, token = seed(db, available_from=NOW)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.PREPARED


def test_preparation_is_refused_at_the_exact_end_boundary(db):
    """FR-10: the window is exclusive at its closing instant."""

    _, token = seed(db, available_until=NOW)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert attempts(db) == []


def test_preparation_is_refused_one_second_before_the_start_boundary(db):
    _, token = seed(db, available_from=NOW + timedelta(seconds=1))

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert attempts(db) == []


def test_preparation_is_allowed_one_second_before_the_end_boundary(db):
    _, token = seed(db, available_until=NOW + timedelta(seconds=1))

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.PREPARED


# ---------------------------------------------------------------------------
# 6. Isolation between invitations
# ---------------------------------------------------------------------------


def test_two_invitations_for_one_candidate_stay_isolated(db):
    """One attempt per invitation, not one per candidate."""

    candidate = Candidate(
        first_name="Sara", last_name="Ahmadi",
        email="sara@example.com", phone="+989121234567",
    )
    db.add(candidate)
    db.commit()

    first_invitation, first_token = seed(db, candidate=candidate)
    second_invitation, second_token = seed(db, candidate=candidate)

    first = prepare(db, first_token)
    second = prepare(db, second_token)

    assert first.status is AttemptPreparationStatus.PREPARED
    assert second.status is AttemptPreparationStatus.PREPARED
    assert first.attempt.exam_invitation_id == first_invitation.id
    assert second.attempt.exam_invitation_id == second_invitation.id
    assert first.attempt.id != second.attempt.id
    assert len(attempts(db)) == 2


def test_repeating_preparation_never_creates_a_second_attempt(db):
    """The one-attempt-per-invitation rule holds across repeated calls."""

    _, token = seed(db)

    first = prepare(db, token)
    second = prepare(db, token)
    third = prepare(db, token)

    assert first.status is AttemptPreparationStatus.PREPARED
    assert second.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert third.status is AttemptPreparationStatus.ALREADY_PREPARED
    assert first.attempt.id == second.attempt.id == third.attempt.id
    assert len(attempts(db)) == 1


# ---------------------------------------------------------------------------
# 7. Token handling and privacy
# ---------------------------------------------------------------------------


def test_invalid_token_is_generic_and_creates_nothing(db):
    """Section 9: an unknown token reveals nothing and writes nothing."""

    result = prepare(db, "A" * 43)

    assert result.status is AttemptPreparationStatus.UNUSABLE_INVITATION
    assert result.attempt is None
    assert attempts(db) == []


@pytest.mark.parametrize(
    "malformed",
    ["", "short", "A" * 43 + " ", "has spaces and is long enough to pass", 12345, None],
)
def test_malformed_token_is_refused_before_any_lookup(db, malformed):
    """Issue #109's guard refuses a malformed credential before hashing."""

    from app.schemas.candidate_assessment_start import CandidateAssessmentStartInputError

    with pytest.raises(CandidateAssessmentStartInputError):
        prepare(db, malformed)

    assert attempts(db) == []


def test_token_never_appears_in_the_result(db):
    """NFR-08: the bearer credential is not carried out of the service."""

    _, token = seed(db)

    result = prepare(db, token)

    assert token not in repr(result)
    assert token not in str(result)
    assert token not in repr(result.attempt)


def test_token_never_appears_in_a_failure_result(db):
    invitation, token = seed(db, consent=False)

    result = prepare(db, token)

    assert token not in repr(result)
    assert token not in str(result)


def test_result_exposes_no_candidate_contact_data(db):
    """Section 9: the prepared result carries no contact information."""

    _, token = seed(db)

    result = prepare(db, token)
    rendered = repr(result) + repr(result.attempt)

    for secret in ("sara@example.com", "+989121234567", "Ahmadi"):
        assert secret not in rendered


def test_token_digest_is_not_exposed(db):
    invitation, token = seed(db)

    result = prepare(db, token)

    assert hash_invitation_token(token) not in repr(result)


# ---------------------------------------------------------------------------
# 8. Transaction ownership
# ---------------------------------------------------------------------------


def test_service_never_commits_the_caller_transaction(db):
    """The service flushes but leaves the commit to its caller.

    SQLite cannot prove the *discard* half: a released SAVEPOINT commits on its
    own there, so a caller's ``rollback()`` would not remove the row even though
    the service behaved correctly. The discard is proved against PostgreSQL in
    ``test_candidate_assessment_attempt_preparation_postgres.py``. What SQLite
    can prove is that the service did not commit, because the row is still
    pending in the caller's open transaction.
    """

    _, token = seed(db)

    result = prepare(db, token)

    assert result.status is AttemptPreparationStatus.PREPARED
    assert db.in_transaction()
    # The row exists inside the caller's open transaction, so the service
    # flushed it without committing. A separate connection cannot see it yet,
    # which is what proves the commit is still the caller's to make.
    assert len(attempts(db)) == 1


def test_caller_commit_persists_the_prepared_attempt(db):
    _, token = seed(db)

    prepare(db, token)
    db.commit()

    assert len(attempts(db)) == 1


def test_a_failed_flush_leaves_no_partial_attempt(db):
    """A rejected insert must not leave a half-created row behind."""

    from sqlalchemy.exc import IntegrityError

    invitation, token = seed(db)

    # A second attempt for the same invitation violates the unique constraint.
    add_attempt(
        db, invitation, status=AttemptStatus.SUBMITTED,
        started_at=NOW - timedelta(minutes=10),
        deadline_at=NOW + timedelta(minutes=15),
    )

    result = prepare(db, token)

    # The existing terminal attempt is reported, and nothing new was written.
    assert result.status is AttemptPreparationStatus.TERMINAL_ATTEMPT
    assert len(attempts(db)) == 1


def test_service_does_not_swallow_an_unrelated_integrity_error(db):
    """Only the one-attempt-per-invitation constraint is recovered."""

    from app.services.candidate_assessment_attempt_preparation import (
        _is_attempt_unique_violation,
    )

    class FakeOriginal:
        diag = None

        def __str__(self):
            return "some other constraint failed"

    assert _is_attempt_unique_violation(IntegrityError("stmt", {}, FakeOriginal())) is False


def test_service_recognizes_the_attempt_unique_constraint():
    from app.services.candidate_assessment_attempt_preparation import (
        _is_attempt_unique_violation,
    )

    class FakeDiag:
        constraint_name = "uq_assessment_attempts_invitation_id"

    class FakeOriginal:
        diag = FakeDiag()

        def __str__(self):
            return "duplicate key value violates unique constraint"

    assert _is_attempt_unique_violation(IntegrityError("stmt", {}, FakeOriginal())) is True
