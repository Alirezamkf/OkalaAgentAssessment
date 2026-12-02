"""Issue #97 focused tests for the candidate recording-consent service.

The service is exercised against a real SQLAlchemy session with foreign keys
enforced, so invitation resolution and consent persistence are the production
path.

What SQLite can and cannot prove here
-------------------------------------
SQLite ignores ``FOR UPDATE``, so these tests prove the *policy*: the identity
precondition, the invitation eligibility rules, one-time semantics, the
server-controlled version, and transaction behaviour. They do not prove
serialization. ``test_candidate_consent_postgres.py`` proves that against real
PostgreSQL, where the row lock and the unique constraint actually block.

PRD rules under test: section 5.2 (page 4), FR-15 (page 7), FR-16 (page 8),
section 9 (page 12), section 11.3 items 4 and 5 (page 13), NFR-08 (page 13).
"""

from datetime import datetime, timedelta, timezone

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
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.schemas.candidate_consent import (
    CandidateConsentInputError,
    CandidateConsentSubmissionRequest,
)
from app.services.candidate_consent import (
    CONSENT_TEXT_VERSION,
    ConsentSubmissionStatus,
    record_candidate_consent,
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


def make_hr(db: Session) -> HRUser:
    user = HRUser(
        id=1, username="hr", password_hash="hash",
        first_name="Test", last_name="HR", position="Recruiter",
    )
    db.add(user)
    db.flush()
    return user


def make_exam(
    db: Session,
    hr: HRUser,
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
    email: str | None = "sara@example.com",
    phone: str | None = "+989121234567",
) -> Candidate:
    candidate = Candidate(
        id=candidate_id,
        first_name="Sara",
        last_name="Ahmadi",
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
    identity_verified_at: datetime | None = None,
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
        identity_verified_at=identity_verified_at,
    )
    db.add(invitation)
    db.flush()
    return invitation, raw


def make_request(token: str) -> CandidateConsentSubmissionRequest:
    return CandidateConsentSubmissionRequest(token=token, accepted=True)


def record(db: Session, token: str, at: datetime = NOW):
    return record_candidate_consent(db, make_request(token), now_fn=clock(at))


def seed(db: Session, *, verified: bool = True):
    """One published exam, one candidate, one invitation.

    ``verified`` controls whether Issue #96's identity record is present, which is
    the FR-15 precondition for consent.
    """

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db,
        exam,
        candidate,
        identity_verified_at=NOW - timedelta(minutes=5) if verified else None,
    )
    db.commit()
    return hr, exam, candidate, invitation, raw


def consents(db: Session) -> list[CandidateConsent]:
    return list(db.scalars(select(CandidateConsent)).all())


def reload_invitation(db: Session, invitation_id: int) -> ExamInvitation:
    db.expire_all()
    invitation = db.get(ExamInvitation, invitation_id)
    assert invitation is not None
    return invitation


# ---------------------------------------------------------------------------
# 1. Successful acceptance after identity verification
# ---------------------------------------------------------------------------


def test_consent_is_recorded_after_identity_verification(db: Session) -> None:
    """FR-15 and section 5.2: identity first, then consent."""

    _, _, _, invitation, raw = seed(db)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ACCEPTED
    assert result.accepted is True
    assert result.created is True
    assert result.response is not None
    assert result.response.accepted is True

    rows = consents(db)
    assert len(rows) == 1
    assert rows[0].exam_invitation_id == invitation.id


def test_acceptance_timestamp_comes_from_the_server_clock(db: Session) -> None:
    """FR-15: the acceptance instant is the server's, not the client's."""

    _, _, _, _, raw = seed(db)
    at = NOW + timedelta(hours=1)

    result = record(db, raw, at=at)
    db.commit()

    assert result.response is not None
    assert result.response.accepted_at == at
    assert consents(db)[0].accepted_at.replace(tzinfo=timezone.utc) == at


def test_acceptance_timestamp_is_timezone_aware(db: Session) -> None:
    _, _, _, _, raw = seed(db)

    result = record(db, raw)
    db.commit()

    assert result.response is not None
    assert result.response.accepted_at.tzinfo is not None
    assert result.response.accepted_at.utcoffset() is not None


def test_consent_text_version_is_persisted_from_the_server_constant(
    db: Session,
) -> None:
    """FR-15: the accepted text version is stored with the acceptance."""

    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    assert CONSENT_TEXT_VERSION == 1
    assert consents(db)[0].consent_text_version == CONSENT_TEXT_VERSION


def test_consent_text_version_is_not_nullable() -> None:
    """Every consent row must state which text it accepted."""

    assert CandidateConsent.__table__.c.consent_text_version.nullable is False


def test_consent_row_stores_no_consent_wording(db: Session) -> None:
    """DD-15 keeps the wording in the Frontend; only the version is stored."""

    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    columns = set(CandidateConsent.__table__.c.keys())
    assert columns == {
        "id",
        "exam_invitation_id",
        "accepted_at",
        "consent_text_version",
    }
    for forbidden in ("consent_text", "text", "wording", "content_id", "decision"):
        assert forbidden not in columns


def test_response_does_not_expose_the_version(db: Session) -> None:
    """Issue #97: persist the version, do not expose it to the client."""

    _, _, _, _, raw = seed(db)

    result = record(db, raw)
    db.commit()

    assert result.response is not None
    payload = result.response.model_dump_json()
    assert "version" not in payload.lower()
    assert set(type(result.response).model_fields) == {"accepted", "accepted_at"}


# ---------------------------------------------------------------------------
# 2. Missing identity verification
# ---------------------------------------------------------------------------


def test_consent_without_identity_verification_is_refused(db: Session) -> None:
    """FR-15: consent cannot be recorded before identity is established."""

    _, _, _, _, raw = seed(db, verified=False)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.IDENTITY_NOT_VERIFIED
    assert result.accepted is False
    assert result.response is None
    assert consents(db) == []


def test_identity_not_verified_creates_no_row_and_changes_nothing(
    db: Session,
) -> None:
    _, _, _, invitation, raw = seed(db, verified=False)

    record(db, raw)
    db.commit()

    assert consents(db) == []
    refreshed = reload_invitation(db, invitation.id)
    assert refreshed.identity_verified_at is None
    assert refreshed.failed_identity_attempts == 0
    assert refreshed.identity_locked_until is None


def test_consent_is_accepted_once_identity_is_recorded(db: Session) -> None:
    """The same invitation succeeds after the verification timestamp appears."""

    _, _, _, invitation, raw = seed(db, verified=False)

    assert record(db, raw).status is ConsentSubmissionStatus.IDENTITY_NOT_VERIFIED
    db.commit()

    refreshed = reload_invitation(db, invitation.id)
    refreshed.identity_verified_at = NOW - timedelta(seconds=1)
    db.commit()

    assert record(db, raw).status is ConsentSubmissionStatus.ACCEPTED
    db.commit()
    assert len(consents(db)) == 1


# ---------------------------------------------------------------------------
# 3. Invalid and ineligible invitations
# ---------------------------------------------------------------------------


def test_unknown_token_is_refused(db: Session) -> None:
    seed(db)

    result = record(db, generate_invitation_token())
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert result.response is None
    assert consents(db) == []


def test_malformed_token_is_refused_before_any_query(db: Session) -> None:
    """The token guard runs first, so a malformed token costs no query."""

    seed(db)

    with pytest.raises(CandidateConsentInputError):
        record_candidate_consent(db, make_request("short"), now_fn=clock(NOW))

    assert consents(db) == []


def test_token_with_illegal_characters_is_refused(db: Session) -> None:
    seed(db)

    with pytest.raises(CandidateConsentInputError):
        record_candidate_consent(
            db,
            make_request("A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW"),
            now_fn=clock(NOW),
        )

    assert consents(db) == []


def test_not_yet_active_exam_is_refused(db: Session) -> None:
    """Section 5.2 step 2: the link window is checked before identity."""

    hr = make_hr(db)
    exam = make_exam(
        db, hr, available_from=NOW + DAY, available_until=NOW + 2 * DAY
    )
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_expired_invitation_is_refused(db: Session) -> None:
    """Section 9: after the window, no start and no consent."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db,
        exam,
        candidate,
        expires_at=NOW - timedelta(minutes=1),
        identity_verified_at=NOW - timedelta(minutes=5),
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_cancelled_invitation_is_refused(db: Session) -> None:
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db,
        exam,
        candidate,
        status=InvitationStatus.CANCELLED,
        identity_verified_at=NOW - timedelta(minutes=5),
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_cancelled_exam_is_refused(db: Session) -> None:
    hr = make_hr(db)
    exam = make_exam(db, hr, status=ExamStatus.CANCELLED)
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_unpublished_exam_is_refused(db: Session) -> None:
    hr = make_hr(db)
    exam = make_exam(db, hr, status=ExamStatus.CREATED)
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_terminal_attempt_is_refused(db: Session) -> None:
    """A submitted attempt cannot collect a new consent."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.add(
        AssessmentAttempt(
            exam_invitation_id=invitation.id,
            candidate_id=candidate.id,
            exam_id=exam.id,
            status=AttemptStatus.SUBMITTED,
            started_at=NOW - timedelta(minutes=30),
            deadline_at=NOW - timedelta(minutes=5),
            completed_at=NOW - timedelta(minutes=6),
        )
    )
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_in_progress_attempt_without_consent_is_refused(db: Session) -> None:
    """Section 5.2: consent precedes the start, so it cannot be created after it.

    Section 5.3 permits re-entry with the same link, but re-entry does not
    authorize collecting a consent that was never collected. The submission is
    refused and nothing is written.
    """

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    attempt = AssessmentAttempt(
        exam_invitation_id=invitation.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        status=AttemptStatus.IN_PROGRESS,
        started_at=NOW - timedelta(minutes=5),
        deadline_at=NOW + timedelta(minutes=20),
    )
    db.add(attempt)
    db.commit()
    attempt_id = attempt.id

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ATTEMPT_ALREADY_STARTED
    assert result.accepted is False
    assert result.response is None
    assert consents(db) == []

    # The attempt is untouched: still running, same start, same deadline.
    db.expire_all()
    stored = db.get(AssessmentAttempt, attempt_id)
    assert stored is not None
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None
    assert stored.completed_at is None


def test_in_progress_attempt_with_existing_consent_returns_it_unchanged(
    db: Session,
) -> None:
    """Re-entry reports the consent already on record, without changing it."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=30)
    )
    db.commit()

    # The consent was collected before the start, as the PRD requires.
    accepted_at = NOW - timedelta(minutes=20)
    first = record(db, raw, at=accepted_at)
    db.commit()
    assert first.status is ConsentSubmissionStatus.ACCEPTED

    # Then the attempt starts and the candidate re-enters the link.
    db.add(
        AssessmentAttempt(
            exam_invitation_id=invitation.id,
            candidate_id=candidate.id,
            exam_id=exam.id,
            status=AttemptStatus.IN_PROGRESS,
            started_at=NOW - timedelta(minutes=10),
            deadline_at=NOW + timedelta(minutes=15),
        )
    )
    db.commit()

    result = record(db, raw, at=NOW)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert result.created is False
    assert result.response is not None
    # The original instant is preserved, not the re-entry time.
    assert result.response.accepted_at == accepted_at
    assert len(consents(db)) == 1
    assert consents(db)[0].accepted_at.replace(tzinfo=timezone.utc) == accepted_at
    assert consents(db)[0].consent_text_version == CONSENT_TEXT_VERSION


# ---------------------------------------------------------------------------
# 4. One-time semantics
# ---------------------------------------------------------------------------


def test_repeated_submission_preserves_the_original_timestamp(db: Session) -> None:
    """A repeat is not an update: the first acceptance instant stands."""

    _, _, _, _, raw = seed(db)
    first = NOW + timedelta(minutes=10)
    later = NOW + timedelta(hours=2)

    first_result = record(db, raw, at=first)
    db.commit()
    second_result = record(db, raw, at=later)
    db.commit()

    assert first_result.status is ConsentSubmissionStatus.ACCEPTED
    assert second_result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert second_result.created is False
    assert second_result.response is not None
    assert second_result.response.accepted_at == first
    assert len(consents(db)) == 1
    assert consents(db)[0].accepted_at.replace(tzinfo=timezone.utc) == first


def test_repeated_submission_preserves_the_original_version(db: Session) -> None:
    """The recorded version is never rewritten by a later submission."""

    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    row = consents(db)[0]
    row.consent_text_version = 7
    db.commit()

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert consents(db)[0].consent_text_version == 7


def test_many_repeats_create_exactly_one_row(db: Session) -> None:
    _, _, _, _, raw = seed(db)

    for offset in range(5):
        record(db, raw, at=NOW + timedelta(minutes=offset))
        db.commit()

    assert len(consents(db)) == 1


def test_unique_constraint_prevents_a_second_row(db: Session) -> None:
    """The database, not only the service, enforces one consent per invitation."""

    from sqlalchemy.exc import IntegrityError

    _, _, _, invitation, raw = seed(db)
    record(db, raw)
    db.commit()

    duplicate = CandidateConsent(
        exam_invitation_id=invitation.id,
        accepted_at=NOW,
        consent_text_version=CONSENT_TEXT_VERSION,
    )
    db.add(duplicate)

    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()

    assert len(consents(db)) == 1


def test_consent_is_per_invitation_not_per_candidate(db: Session) -> None:
    """One global Candidate may hold independent consents for two invitations."""

    hr = make_hr(db)
    first_exam = make_exam(db, hr, exam_id=1, name="First Exam")
    second_exam = make_exam(db, hr, exam_id=2, name="Second Exam")
    candidate = make_candidate(db)
    _, first_token = make_invitation(
        db, first_exam, candidate, invitation_id=1,
        identity_verified_at=NOW - timedelta(minutes=5),
    )
    _, second_token = make_invitation(
        db, second_exam, candidate, invitation_id=2,
        identity_verified_at=NOW - timedelta(minutes=5),
    )
    db.commit()

    assert record(db, first_token).status is ConsentSubmissionStatus.ACCEPTED
    db.commit()
    assert record(db, second_token).status is ConsentSubmissionStatus.ACCEPTED
    db.commit()

    assert len(consents(db)) == 2


def test_lost_race_is_reported_as_already_accepted(db: Session, monkeypatch) -> None:
    """The IntegrityError recovery path, driven by a real constraint violation.

    ``FOR UPDATE`` normally serializes concurrent submissions, so the recovery
    branch is a safety net that the ordinary path never reaches. To exercise it,
    the pre-insert read is forced to miss an existing row, which is exactly the
    state a submission is in when another transaction commits between its read
    and its insert. The insert then hits the real UNIQUE constraint, and the
    service must report the winner's row rather than raising.
    """

    import app.services.candidate_consent as module

    _, _, _, invitation, raw = seed(db)
    first = NOW + timedelta(minutes=1)
    second = NOW + timedelta(minutes=2)

    # The winner commits first.
    record(db, raw, at=first)
    db.commit()

    real_lookup = module._existing_consent
    calls = {"count": 0}

    def blind_first_lookup(session, invitation_id):
        calls["count"] += 1
        if calls["count"] == 1:
            # Simulate the row not being visible to this transaction yet.
            return None
        return real_lookup(session, invitation_id)

    monkeypatch.setattr(module, "_existing_consent", blind_first_lookup)

    result = record(db, raw, at=second)

    assert result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert result.created is False
    assert result.response is not None
    # The winner's timestamp stands; the loser's attempt did not overwrite it.
    assert result.response.accepted_at == first
    assert len(consents(db)) == 1
    assert consents(db)[0].exam_invitation_id == invitation.id


def test_lost_race_leaves_the_session_usable(db: Session, monkeypatch) -> None:
    """The savepoint must contain the failed insert so the caller can continue."""

    import app.services.candidate_consent as module

    _, _, _, _, raw = seed(db)
    record(db, raw, at=NOW + timedelta(minutes=1))
    db.commit()

    real_lookup = module._existing_consent
    calls = {"count": 0}

    def blind_first_lookup(session, invitation_id):
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_lookup(session, invitation_id)

    monkeypatch.setattr(module, "_existing_consent", blind_first_lookup)

    record(db, raw, at=NOW + timedelta(minutes=2))

    # The session is not in a failed state: a normal query still works and the
    # caller can commit.
    assert len(consents(db)) == 1
    db.commit()
    assert len(consents(db)) == 1


def test_non_consent_integrity_error_is_not_swallowed(db: Session) -> None:
    """Only the one-consent constraint is treated as a lost race."""

    from sqlalchemy.exc import IntegrityError

    from app.services.candidate_consent import is_consent_unique_violation

    _, _, _, invitation, raw = seed(db)

    # A foreign-key violation is a real error, not a race.
    orphan = CandidateConsent(
        exam_invitation_id=999_999,
        accepted_at=NOW,
        consent_text_version=CONSENT_TEXT_VERSION,
    )
    db.add(orphan)

    with pytest.raises(IntegrityError) as error:
        db.flush()

    assert is_consent_unique_violation(error.value) is False
    db.rollback()


def test_consent_unique_violation_is_recognized(db: Session) -> None:
    """The helper must identify the real one-consent constraint violation."""

    from sqlalchemy.exc import IntegrityError

    from app.services.candidate_consent import is_consent_unique_violation

    _, _, _, invitation, raw = seed(db)
    record(db, raw)
    db.commit()

    duplicate = CandidateConsent(
        exam_invitation_id=invitation.id,
        accepted_at=NOW,
        consent_text_version=CONSENT_TEXT_VERSION,
    )
    db.add(duplicate)

    with pytest.raises(IntegrityError) as error:
        db.flush()

    assert is_consent_unique_violation(error.value) is True
    db.rollback()


# ---------------------------------------------------------------------------
# 5. The candidate cannot choose or override the version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field_name",
    ["consent_text_version", "consent_version", "version", "content_id"],
)
def test_request_cannot_supply_a_version(field_name: str) -> None:
    """The version is server-controlled; the request has no field for it."""

    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CandidateConsentSubmissionRequest(
            token="A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0UvW",
            accepted=True,
            **{field_name: 99},
        )


def test_request_contract_has_no_version_field() -> None:
    assert set(CandidateConsentSubmissionRequest.model_fields) == {"token", "accepted"}


def test_service_ignores_a_tampered_version_on_the_request_object(
    db: Session,
) -> None:
    """Even a mutated request object cannot change what is persisted."""

    _, _, _, _, raw = seed(db)
    request = make_request(raw)
    # Simulate a caller that tried to smuggle a version onto the model instance.
    object.__setattr__(request, "consent_text_version", 99)

    record_candidate_consent(db, request, now_fn=clock(NOW))
    db.commit()

    assert consents(db)[0].consent_text_version == CONSENT_TEXT_VERSION


# ---------------------------------------------------------------------------
# 6. No attempt, timer, recording, or question side effects
# ---------------------------------------------------------------------------


def test_consent_creates_no_assessment_attempt(db: Session) -> None:
    """Issue #97: consent alone must not create or start an attempt."""

    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    assert db.scalars(select(AssessmentAttempt)).all() == []


def test_consent_does_not_modify_an_existing_not_started_attempt(
    db: Session,
) -> None:
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    attempt = AssessmentAttempt(
        exam_invitation_id=invitation.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=NOW + timedelta(minutes=25),
    )
    db.add(attempt)
    db.commit()
    attempt_id = attempt.id

    record(db, raw)
    db.commit()

    db.expire_all()
    stored = db.get(AssessmentAttempt, attempt_id)
    assert stored is not None
    assert stored.status is AttemptStatus.NOT_STARTED
    assert stored.started_at is None
    assert stored.completed_at is None


def test_consent_does_not_touch_the_invitation_state(db: Session) -> None:
    """Consent is a prerequisite for the start, not the trigger for it."""

    _, _, _, invitation, raw = seed(db)

    record(db, raw)
    db.commit()

    refreshed = reload_invitation(db, invitation.id)
    assert refreshed.status is InvitationStatus.PENDING
    assert refreshed.identity_verified_at is not None
    assert refreshed.failed_identity_attempts == 0
    assert refreshed.identity_locked_until is None


def test_consent_writes_no_attempt_events(db: Session) -> None:
    """No recording or timer event is produced by a consent submission."""

    from app.models import AttemptEvent

    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    assert db.scalars(select(AttemptEvent)).all() == []


# ---------------------------------------------------------------------------
# 7. Transaction behaviour
# ---------------------------------------------------------------------------


def test_service_never_calls_commit(db: Session, monkeypatch) -> None:
    """The caller owns the transaction, matching the other services.

    This is asserted by intercepting ``Session.commit`` rather than by rolling
    back afterwards. The insert runs inside a savepoint, and on SQLite releasing
    a savepoint commits it, so a post-hoc rollback cannot distinguish "the
    service committed" from "the driver did". The ownership contract is about who
    calls ``commit``, so that is what is checked. ``test_exam_creation`` uses the
    same technique for the same reason.
    """

    commits: list[int] = []

    def record_commit(self) -> None:  # pragma: no cover - only fires on a bug
        commits.append(1)
        raise AssertionError("record_candidate_consent must not commit")

    _, _, _, _, raw = seed(db)
    monkeypatch.setattr(Session, "commit", record_commit)

    result = record(db, raw)

    assert result.status is ConsentSubmissionStatus.ACCEPTED
    assert commits == []


def test_service_never_calls_rollback(db: Session, monkeypatch) -> None:
    """A refusal must not discard the caller's pending work."""

    rollbacks: list[int] = []

    def record_rollback(self) -> None:  # pragma: no cover - only fires on a bug
        rollbacks.append(1)
        raise AssertionError("record_candidate_consent must not roll back")

    _, _, _, _, raw = seed(db, verified=False)
    monkeypatch.setattr(Session, "rollback", record_rollback)

    result = record(db, raw)

    assert result.status is ConsentSubmissionStatus.IDENTITY_NOT_VERIFIED
    assert rollbacks == []


def test_commit_persists_the_consent_row(db: Session) -> None:
    _, _, _, _, raw = seed(db)

    record(db, raw)
    db.commit()

    assert len(consents(db)) == 1


def test_a_refused_submission_leaves_the_session_usable(db: Session) -> None:
    """A refusal is not an error: the caller can keep using the session."""

    _, _, _, _, raw = seed(db, verified=False)

    assert record(db, raw).status is ConsentSubmissionStatus.IDENTITY_NOT_VERIFIED
    db.commit()

    # The session still works for an unrelated read.
    assert db.scalars(select(ExamInvitation)).all() != []


def test_consent_is_visible_to_a_new_session(db: Session) -> None:
    """Persistence is real, not just an identity-map artefact."""

    _, _, _, invitation, raw = seed(db)
    record(db, raw)
    db.commit()

    engine = db.get_bind()
    with Session(engine) as other:
        rows = other.scalars(select(CandidateConsent)).all()
        assert len(rows) == 1
        assert rows[0].exam_invitation_id == invitation.id
        assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


# ---------------------------------------------------------------------------
# 8. No token leakage
# ---------------------------------------------------------------------------


def test_input_error_never_echoes_the_token() -> None:
    secret = "A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW"

    with pytest.raises(CandidateConsentInputError) as error:
        record_candidate_consent(
            None,  # type: ignore[arg-type] - never reached: the guard runs first
            make_request(secret),
            now_fn=clock(NOW),
        )

    assert secret not in str(error.value)
    assert str(error.value) == "Invalid invitation token"


def test_refusal_result_carries_no_token_or_candidate_data(db: Session) -> None:
    """A refusal must not leak the token, the candidate, or the exam."""

    _, _, _, _, raw = seed(db, verified=False)

    result = record(db, raw)
    db.commit()

    assert result.response is None
    rendered = repr(result)
    assert raw not in rendered
    assert "sara@example.com" not in rendered
    assert "+989121234567" not in rendered


def test_success_response_carries_no_token_or_candidate_data(db: Session) -> None:
    _, _, _, _, raw = seed(db)

    result = record(db, raw)
    db.commit()

    assert result.response is not None
    payload = result.response.model_dump_json()
    assert raw not in payload
    assert "sara@example.com" not in payload
    assert "+989121234567" not in payload
    assert "candidate" not in payload.lower()


def test_service_does_not_log_the_token(db: Session, caplog) -> None:
    """NFR-08: the raw token never reaches the log."""

    import logging

    _, _, _, _, raw = seed(db)

    with caplog.at_level(logging.DEBUG):
        record(db, raw)
        db.commit()

    assert raw not in caplog.text


# ---------------------------------------------------------------------------
# 9. Rejection is never persisted
# ---------------------------------------------------------------------------


def test_rejection_cannot_be_submitted_so_no_row_is_created(db: Session) -> None:
    """Section 9: rejection is frontend-only and creates no record."""

    from pydantic import ValidationError

    _, _, _, _, raw = seed(db)

    with pytest.raises(ValidationError):
        CandidateConsentSubmissionRequest(token=raw, accepted=False)

    assert consents(db) == []


def test_service_has_no_revocation_or_update_operation() -> None:
    """Issue #97: no candidate-flow operation may change an accepted consent."""

    import app.services.candidate_consent as module

    public = {
        name for name in dir(module)
        if not name.startswith("_") and callable(getattr(module, name))
    }

    for forbidden in ("revoke", "withdraw", "update", "delete", "change"):
        assert not any(forbidden in name.lower() for name in public)


# ---------------------------------------------------------------------------
# 10. Authoritative state is re-read under the invitation lock
# ---------------------------------------------------------------------------
#
# These tests reproduce the Finding 2 race: a state change is committed by
# another transaction between the moment the invitation is first resolved and
# the moment this transaction would write. The service must act on the locked,
# refreshed state and not on a pre-lock snapshot.
#
# SQLite ignores ``FOR UPDATE``, so the lock itself is not what is proved here;
# ``test_candidate_consent_postgres.py`` proves that. What these tests prove is
# the part that is portable and that the bug actually lived in: the decision is
# recomputed from refreshed database values, so a committed cancellation or a
# committed start is honoured even when the session already holds the old
# objects in its identity map.


def _commit_elsewhere(db: Session, mutate) -> None:
    """Apply ``mutate`` in a separate session and commit it.

    A second session on the same engine is a second connection, so this is a
    real commit by another transaction rather than an in-session flush. The
    caller's session keeps its already-loaded objects, which is exactly the
    stale-identity-map condition the fix has to survive.
    """

    with Session(db.get_bind()) as other:
        mutate(other)
        other.commit()


def test_invitation_cancelled_before_the_locked_read_is_refused(db: Session) -> None:
    """A cancellation committed before the write must prevent consent creation."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.commit()
    invitation_id = invitation.id

    # The caller's session now holds a Pending invitation in its identity map.
    assert invitation.status is InvitationStatus.PENDING

    def cancel(other: Session) -> None:
        stored = other.get(ExamInvitation, invitation_id)
        stored.status = InvitationStatus.CANCELLED

    _commit_elsewhere(db, cancel)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert result.response is None
    assert consents(db) == []


def test_exam_cancelled_before_the_locked_read_is_refused(db: Session) -> None:
    """An exam cancellation committed before the write must also refuse."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    db.commit()
    exam_id = exam.id

    assert exam.status is ExamStatus.PUBLISHED

    def cancel(other: Session) -> None:
        stored = other.get(Exam, exam_id)
        stored.status = ExamStatus.CANCELLED

    _commit_elsewhere(db, cancel)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_attempt_started_before_the_locked_read_is_refused(db: Session) -> None:
    """A start committed before the write must prevent first-time consent.

    The session already holds a Not Started attempt, so a decision made from the
    identity map would wrongly create the consent.
    """

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    attempt = AssessmentAttempt(
        exam_invitation_id=invitation.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=NOW + timedelta(minutes=25),
    )
    db.add(attempt)
    db.commit()
    attempt_id = attempt.id

    assert attempt.status is AttemptStatus.NOT_STARTED

    def start(other: Session) -> None:
        stored = other.get(AssessmentAttempt, attempt_id)
        stored.status = AttemptStatus.IN_PROGRESS
        stored.started_at = NOW - timedelta(minutes=1)
        stored.deadline_at = NOW + timedelta(minutes=24)

    _commit_elsewhere(db, start)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ATTEMPT_ALREADY_STARTED
    assert result.response is None
    assert consents(db) == []

    # The attempt was not modified by the refusal.
    db.expire_all()
    stored = db.get(AssessmentAttempt, attempt_id)
    assert stored.status is AttemptStatus.IN_PROGRESS
    assert stored.started_at is not None


def test_terminal_attempt_before_the_locked_read_is_refused(db: Session) -> None:
    """An attempt that reached a terminal state before the write is refused."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=5)
    )
    attempt = AssessmentAttempt(
        exam_invitation_id=invitation.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=NOW + timedelta(minutes=25),
    )
    db.add(attempt)
    db.commit()
    attempt_id = attempt.id

    def submit(other: Session) -> None:
        stored = other.get(AssessmentAttempt, attempt_id)
        stored.status = AttemptStatus.SUBMITTED
        stored.started_at = NOW - timedelta(minutes=20)
        stored.deadline_at = NOW + timedelta(minutes=5)
        stored.completed_at = NOW - timedelta(minutes=1)

    _commit_elsewhere(db, submit)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.UNUSABLE_INVITATION
    assert consents(db) == []


def test_identity_verified_after_the_initial_resolution_is_honoured(
    db: Session,
) -> None:
    """The precondition is read under the lock, not from the earlier snapshot.

    The mirror image of the race: the session holds an unverified invitation, and
    verification is committed elsewhere before the write. Acting on the stale copy
    would refuse a submission that is now legitimate.
    """

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(db, exam, candidate)
    db.commit()
    invitation_id = invitation.id

    assert invitation.identity_verified_at is None

    verified_at = NOW - timedelta(minutes=2)

    def verify(other: Session) -> None:
        stored = other.get(ExamInvitation, invitation_id)
        stored.identity_verified_at = verified_at

    _commit_elsewhere(db, verify)

    result = record(db, raw)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ACCEPTED
    assert len(consents(db)) == 1
    assert consents(db)[0].consent_text_version == CONSENT_TEXT_VERSION


def test_cancellation_after_a_recorded_consent_still_reports_it(db: Session) -> None:
    """A cancellation does not erase the consent already on record.

    Reading an existing row creates nothing, so the honest answer survives even
    when the invitation is no longer usable.
    """

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, identity_verified_at=NOW - timedelta(minutes=30)
    )
    db.commit()
    invitation_id = invitation.id

    accepted_at = NOW - timedelta(minutes=20)
    assert record(db, raw, at=accepted_at).status is ConsentSubmissionStatus.ACCEPTED
    db.commit()

    def cancel(other: Session) -> None:
        stored = other.get(ExamInvitation, invitation_id)
        stored.status = InvitationStatus.CANCELLED

    _commit_elsewhere(db, cancel)

    result = record(db, raw, at=NOW)
    db.commit()

    assert result.status is ConsentSubmissionStatus.ALREADY_ACCEPTED
    assert result.response is not None
    assert result.response.accepted_at == accepted_at
    assert len(consents(db)) == 1
