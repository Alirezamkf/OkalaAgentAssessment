"""Issue #88 focused tests for the candidate identity verification service.

The service is exercised against a real SQLAlchemy session with foreign keys
enforced, so the invitation -> Candidate resolution is the production path and
not a stub. No HTTP layer is involved: the endpoint is Issue #91.

Rules under test: any one registered contact identifier verifies (the current
product requirement, which supersedes the stricter reading of FR-12, section 5.2
step 3 and DD-04), every submitted identifier must match, section 5.3 (page 5),
section 9 (page 12), NFR-08 (page 13).
"""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.sqlite import INTEGER
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.sql.sqltypes import BigInteger
from pydantic import ValidationError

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
from app.services.candidate_identity_verification import (
    verify_candidate_identity,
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


@pytest.fixture
def db():
    """Isolated in-memory SQLite DB with FK enforcement; no production DB."""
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

    with Session(engine) as session:
        yield session
    engine.dispose()


def clock(at: datetime = NOW):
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


def verify(db: Session, request, at: datetime = NOW):
    return verify_candidate_identity(db, request, now_fn=clock(at))


def seed_both(db: Session):
    """A published exam with one invitation for a candidate with email and phone."""
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(db, exam, candidate)
    db.commit()
    return hr, exam, candidate, invitation, raw


# ---------------------------------------------------------------------------
# Email-only, phone-only, and dual-identifier candidates
# ---------------------------------------------------------------------------


def test_email_only_candidate_verifies_with_matching_email(db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email="sara@example.com", phone=None)
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.VERIFIED
    assert result.verified is True
    assert result.identity_checked is True


def test_email_only_candidate_verifies_with_an_extra_phone(db):
    """An unregistered identifier is ignored; the registered one still matches."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email="sara@example.com", phone=None)
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(
        db,
        make_request(raw, email="sara@example.com", phone="+989351112233"),
    )

    assert result.response.outcome is Outcome.VERIFIED


def test_phone_only_candidate_verifies_with_matching_phone(db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email=None, phone="+989121234567")
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, phone="+989121234567"))

    assert result.response.outcome is Outcome.VERIFIED


def test_dual_identifier_candidate_verifies_when_both_match(db):
    """Both registered identifiers supplied and both match."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email="sara@example.com", phone="+989121234567")
    )

    assert result.response.outcome is Outcome.VERIFIED


def test_dual_identifier_candidate_verifies_with_phone_alone(db):
    """A candidate with both on record can sign in with the correct phone alone."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, phone="+989121234567"))

    assert result.response.outcome is Outcome.VERIFIED
    assert result.verified is True


def test_dual_identifier_candidate_verifies_with_email_alone(db):
    """A candidate with both on record can sign in with the correct email alone."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.VERIFIED
    assert result.verified is True


# ---------------------------------------------------------------------------
# Mismatched registered identifiers
# ---------------------------------------------------------------------------


def test_wrong_registered_email_is_a_mismatch(db):
    """Both submitted, one wrong: the attempt fails even though the phone matches."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email="other@example.com", phone="+989121234567")
    )

    assert result.response.outcome is Outcome.MISMATCH


def test_wrong_registered_phone_is_a_mismatch(db):
    """Both submitted, one wrong: the attempt fails even though the email matches."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email="sara@example.com", phone="+989351112233")
    )

    assert result.response.outcome is Outcome.MISMATCH


def test_both_registered_identifiers_wrong_is_a_mismatch(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email="other@example.com", phone="+989351112233")
    )

    assert result.response.outcome is Outcome.MISMATCH


def test_dual_identifier_candidate_wrong_email_alone_is_a_mismatch(db):
    """A wrong email alone cannot verify, even though a phone is on record."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, email="other@example.com"))

    assert result.response.outcome is Outcome.MISMATCH


def test_dual_identifier_candidate_wrong_phone_alone_is_a_mismatch(db):
    """A wrong phone alone cannot verify, even though an email is on record."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, phone="+989351112233"))

    assert result.response.outcome is Outcome.MISMATCH


def test_phone_only_candidate_cannot_verify_with_email_only(db):
    """An email the candidate never registered cannot stand in for the phone."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email=None, phone="+989121234567")
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.MISMATCH


def test_candidate_with_no_registered_contact_cannot_verify(db):
    """Fail closed: nothing to compare against means no identity claim holds."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email=None, phone=None)
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.MISMATCH


def test_anonymized_candidate_cannot_verify(db):
    """A retention-anonymized row is never a valid identity, even if it lingers."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(
        db, first_name="Deleted", last_name="Deleted", email=None, phone=None
    )
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.MISMATCH


def test_stored_phone_that_cannot_be_canonicalized_fails_closed(db):
    """A registered but unparseable phone must not be treated as absent."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email="sara@example.com", phone="not-a-number")
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com"))

    assert result.response.outcome is Outcome.MISMATCH


# ---------------------------------------------------------------------------
# Email normalization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "submitted",
    ["SARA@EXAMPLE.COM", "Sara@Example.com", "  sara@example.com  "],
)
def test_email_matching_is_case_insensitive(db, submitted: str):
    """FR-12: email is compared without regard to letter case."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email=submitted, phone="+989121234567")
    )

    assert result.response.outcome is Outcome.VERIFIED


def test_stored_email_is_compared_case_insensitively(db):
    """A stored mixed-case email still matches a lower-case submission."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email="Sara.Ahmadi@Example.COM", phone=None)
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, email="sara.ahmadi@example.com"))

    assert result.response.outcome is Outcome.VERIFIED


# ---------------------------------------------------------------------------
# Phone normalization
# ---------------------------------------------------------------------------


def test_national_phone_with_region_matches_stored_e164(db):
    """Equivalent national and international forms compare equally."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db,
        make_request(
            raw, email="sara@example.com", phone="09121234567", phone_region="IR"
        ),
    )

    assert result.response.outcome is Outcome.VERIFIED


def test_international_phone_matches_without_region(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(
        db, make_request(raw, email="sara@example.com", phone="+98 912 123 4567")
    )

    assert result.response.outcome is Outcome.VERIFIED


def test_ambiguous_national_phone_without_region_is_an_input_error(db):
    """No country calling code is guessed for an ambiguous national number."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    with pytest.raises(CandidateIdentityInputError) as error:
        verify(db, make_request(raw, email="sara@example.com", phone="09121234567"))

    assert "phone region is required" in str(error.value)


def test_invalid_phone_is_an_input_error(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    with pytest.raises(CandidateIdentityInputError) as error:
        verify(db, make_request(raw, email="sara@example.com", phone="+9800000000"))

    assert "Invalid phone number" in str(error.value)


def test_differently_formatted_but_equivalent_phone_verifies(db):
    """Registration stored E.164; a spaced national form must still match."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, email=None, phone="+989121234567")
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    result = verify(db, make_request(raw, phone="0912 123 4567", phone_region="IR"))

    assert result.response.outcome is Outcome.VERIFIED


# ---------------------------------------------------------------------------
# Generic mismatch behaviour
# ---------------------------------------------------------------------------


def test_every_failure_mode_returns_the_same_outcome(db):
    """Section 9: one generic result, never which field was wrong."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    _, raw = make_invitation(db, exam, candidate)
    db.commit()

    failures = [
        make_request(raw, email="wrong@example.com", phone="+989121234567"),
        make_request(raw, email="sara@example.com", phone="+989351112233"),
        make_request(raw, email="wrong@example.com", phone="+989351112233"),
        make_request(raw, email="wrong@example.com"),
        make_request(raw, phone="+989351112233"),
    ]

    outcomes = {verify(db, request).response.outcome for request in failures}

    assert outcomes == {Outcome.MISMATCH}


def test_mismatch_response_carries_no_detail(db):
    """The serialized response has one field and no identifying content."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, email="wrong@example.com"))
    payload = result.response.model_dump_json()

    assert payload == '{"outcome":"Mismatch","retry_after_seconds":null}'
    for forbidden in (
        "sara", "example.com", "98912", "candidate", "token",
        "invitation", "exam", "email", "phone",
    ):
        assert forbidden not in payload.lower()


def test_invalid_invitation_looks_the_same_as_a_wrong_identity(db):
    """Section 9: an unusable link must not reveal whether a candidate exists."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    unknown = verify(
        db, make_request(generate_invitation_token(), email="sara@example.com")
    )
    wrong = verify(db, make_request(raw, email="wrong@example.com"))

    assert unknown.response == wrong.response


# ---------------------------------------------------------------------------
# Invalid invitations
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "token_factory",
    [
        lambda: generate_invitation_token(),
        lambda: "A" * 43,
        lambda: "not-a-real-token-but-long-enough",
    ],
)
def test_unknown_token_is_a_generic_mismatch(db, token_factory):
    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(token_factory(), email="sara@example.com"))

    assert result.response.outcome is Outcome.MISMATCH
    assert result.identity_checked is False


def test_malformed_token_is_an_input_error(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    with pytest.raises(CandidateIdentityInputError) as error:
        verify(db, make_request("short", email="sara@example.com"))

    assert "Invalid invitation token" in str(error.value)


def test_expired_invitation_is_a_mismatch_and_not_identity_checked(db):
    """Section 5.2 puts the window check before identity, so no claim is tested."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    _, raw = make_invitation(db, exam, candidate, expires_at=NOW - timedelta(hours=1))
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert result.response.outcome is Outcome.MISMATCH
    assert result.identity_checked is False
    assert result.invitation.response.outcome.value == "Expired"


def test_cancelled_invitation_is_a_mismatch_and_not_identity_checked(db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    _, raw = make_invitation(
        db, exam, candidate, status=InvitationStatus.CANCELLED
    )
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert result.response.outcome is Outcome.MISMATCH
    assert result.identity_checked is False


def test_not_yet_active_exam_is_a_mismatch_and_not_identity_checked(db):
    hr = make_hr(db)
    exam = make_exam(db, hr, available_from=NOW + DAY, available_until=NOW + 2 * DAY)
    candidate = make_candidate(db)
    _, raw = make_invitation(db, exam, candidate, expires_at=NOW + 2 * DAY)
    db.commit()

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert result.response.outcome is Outcome.MISMATCH
    assert result.identity_checked is False


# ---------------------------------------------------------------------------
# Multiple invitations for one global Candidate
# ---------------------------------------------------------------------------


def test_one_candidate_verifies_through_invitations_for_two_exams(db):
    """Candidate identity is global; invitations are exam-specific."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    _, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    _, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    first = verify(db, make_request(raw_one, email="sara@example.com", phone="+989121234567"))
    second = verify(db, make_request(raw_two, email="sara@example.com", phone="+989121234567"))

    assert first.response.outcome is Outcome.VERIFIED
    assert second.response.outcome is Outcome.VERIFIED
    assert first.invitation.invitation.id != second.invitation.invitation.id


def test_two_invitations_remain_independently_scoped(db):
    """Each verification resolves the Candidate of the invitation it presented."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    sara = make_candidate(db, candidate_id=1, email="sara@example.com", phone=None)
    reza = make_candidate(
        db, candidate_id=2, first_name="Reza", last_name="Karimi",
        email="reza@example.com", phone="+989351112233",
    )
    _, raw_sara = make_invitation(db, exam_one, sara, invitation_id=1)
    _, raw_reza = make_invitation(db, exam_two, reza, invitation_id=2)
    db.commit()

    # Sara registered email only, Reza registered both, so each is verified with
    # exactly the identifiers on their own record.
    assert verify(db, make_request(raw_sara, email="sara@example.com")).response.outcome is Outcome.VERIFIED
    assert verify(
        db, make_request(raw_reza, email="reza@example.com", phone="+989351112233")
    ).response.outcome is Outcome.VERIFIED

    # Each token resolves only its own candidate.
    assert verify(db, make_request(raw_sara, email="reza@example.com")).response.outcome is Outcome.MISMATCH
    assert verify(
        db, make_request(raw_reza, email="sara@example.com", phone="+989351112233")
    ).response.outcome is Outcome.MISMATCH


# ---------------------------------------------------------------------------
# Cross-invitation identity substitution
# ---------------------------------------------------------------------------


def test_another_candidates_contacts_cannot_verify(db):
    """A valid invitation for candidate A cannot be satisfied by candidate B."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    sara = make_candidate(db, candidate_id=1, email="sara@example.com", phone=None)
    reza = make_candidate(
        db, candidate_id=2, first_name="Reza", last_name="Karimi",
        email="reza@example.com", phone="+989351112233",
    )
    _, raw_sara = make_invitation(db, exam_one, sara, invitation_id=1)
    make_invitation(db, exam_two, reza, invitation_id=2)
    db.commit()

    result = verify(
        db, make_request(raw_sara, email="reza@example.com", phone="+989351112233")
    )

    assert result.response.outcome is Outcome.MISMATCH


def test_an_extra_candidate_identifier_cannot_switch_identity(db):
    """candidate_id and candidate_code are not part of the contract at all."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    with pytest.raises(ValidationError) as error:
        CandidateIdentityVerificationRequest(
            token=raw,
            email="sara@example.com",
            candidate_id=999,
        )

    # Rejected as an unknown field, so the contract never accepts a selector.
    assert error.value.errors()[0]["type"] == "extra_forbidden"
    assert error.value.errors()[0]["loc"] == ("candidate_id",)


def test_swapping_tokens_does_not_swap_identity(db):
    """Presenting candidate B's token with candidate A's contacts fails."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    sara = make_candidate(db, candidate_id=1, email="sara@example.com", phone=None)
    reza = make_candidate(
        db, candidate_id=2, first_name="Reza", last_name="Karimi",
        email="reza@example.com", phone="+989351112233",
    )
    _, raw_sara = make_invitation(db, exam, sara, invitation_id=1)
    _, raw_reza = make_invitation(db, exam, reza, invitation_id=2)
    db.commit()

    # Sara's contacts against Reza's token.
    assert verify(
        db, make_request(raw_reza, email="sara@example.com", phone="+989351112233")
    ).response.outcome is Outcome.MISMATCH
    # Reza's contacts against Sara's token.
    assert verify(db, make_request(raw_sara, email="reza@example.com")).response.outcome is Outcome.MISMATCH


# ---------------------------------------------------------------------------
# No attempt creation or modification
# ---------------------------------------------------------------------------


def count_attempts(db: Session) -> int:
    return db.scalar(select(func.count()).select_from(AssessmentAttempt)) or 0


def test_verification_creates_no_assessment_attempt(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    assert count_attempts(db) == 0
    verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))
    verify(db, make_request(raw, email="wrong@example.com"))
    assert count_attempts(db) == 0


def test_verification_does_not_modify_an_existing_attempt(db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(db, exam, candidate)
    attempt = AssessmentAttempt(
        id=1,
        exam_invitation_id=invitation.id,
        candidate_id=candidate.id,
        exam_id=exam.id,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=NOW + DAY,
    )
    db.add(attempt)
    db.commit()

    before = (attempt.status, attempt.deadline_at, attempt.started_at)

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))
    db.refresh(attempt)

    assert result.response.outcome is Outcome.VERIFIED
    assert (attempt.status, attempt.deadline_at, attempt.started_at) == before
    assert count_attempts(db) == 1


def test_verification_does_not_change_invitation_state(db):
    hr, exam, candidate, invitation, raw = seed_both(db)

    before = (invitation.status, invitation.expires_at, invitation.token_hash)

    verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))
    db.refresh(invitation)

    assert (invitation.status, invitation.expires_at, invitation.token_hash) == before


def test_verification_does_not_change_candidate_contact_details(db):
    """Verification compares; it never writes the submitted values back."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    before = (candidate.email, candidate.phone)

    verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))
    db.refresh(candidate)

    assert (candidate.email, candidate.phone) == before


# ---------------------------------------------------------------------------
# No session ownership
# ---------------------------------------------------------------------------


def test_service_does_not_commit_or_rollback(db, monkeypatch):
    """The caller owns the transaction; the service must not end it."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    def forbidden(*args, **kwargs):
        raise AssertionError("the service must not end the caller's transaction")

    monkeypatch.setattr(db, "commit", forbidden)
    monkeypatch.setattr(db, "rollback", forbidden)

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert result.response.outcome is Outcome.VERIFIED


def test_service_does_not_flush_pending_caller_work(db):
    """A pending caller write stays pending; validation runs under no_autoflush."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    pending = Candidate(
        id=99, first_name="Pending", last_name="Row", email="p@example.com"
    )
    db.add(pending)

    verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert pending in db.new


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_input_errors_never_contain_the_token_or_contacts(db):
    """NFR-08: no raw token, digest, or contact value in an error message."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    cases = [
        make_request("short", email="sara@example.com"),
        make_request(raw, email="sara@example.com", phone="09121234567"),
        make_request(raw, email="sara@example.com", phone="+9800000000"),
    ]

    for request in cases:
        with pytest.raises(CandidateIdentityInputError) as error:
            verify(db, request)
        message = str(error.value)
        assert raw not in message
        assert "sara@example.com" not in message
        assert "09121234567" not in message


def test_result_does_not_expose_contact_details_or_ids(db):
    """The public response object carries only the outcome."""

    hr, exam, candidate, invitation, raw = seed_both(db)

    result = verify(db, make_request(raw, email="sara@example.com", phone="+989121234567"))

    assert set(result.response.model_dump()) == {"outcome", "retry_after_seconds"}
    serialized = result.response.model_dump_json()
    assert raw not in serialized
    assert hash_invitation_token(raw) not in serialized
    assert str(candidate.id) not in serialized
