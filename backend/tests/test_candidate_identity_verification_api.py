"""Issue #91 API tests for candidate identity verification.

The endpoint is exercised through the real FastAPI app with the real Issue #85,
#88 and #90 services behind it. Nothing is stubbed: the point of this suite is
that the route wires those services together correctly and maps their outcomes
to HTTP without leaking anything.

Rules under test: FR-09 (page 7), section 9 (page 12), section 11.3 (page 13),
NFR-08 (page 13), and the current product rule that any one registered contact
identifier verifies while every submitted identifier must match. That rule
supersedes the stricter reading of FR-12 (page 7), section 5.2 step 3 (page 4)
and DD-04 (page 16).

Concurrency is not tested here. It is a property of the Issue #90 service and is
proven against real PostgreSQL in ``test_candidate_identity_lockout_postgres.py``.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import OperationalError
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
    User,
    InvitationStatus,
)
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.services import candidate_identity_lockout as lockout
from app.services import invitation_validation as validation
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

ENDPOINT = "/api/v1/candidates/identity-verification"
NOW = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# Values that must never appear in a response body or a log line.
SECRET_MARKERS = (
    "sara@example.com",
    "sara.ahmadi@example.com",
    "+989121234567",
    "989121234567",
    "Ahmadi",
)


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


@pytest.fixture
def db():
    """Isolated in-memory SQLite DB with foreign keys enforced."""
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


@pytest.fixture
def clock(monkeypatch):
    """A controllable server clock shared by the validation and lockout services.

    Both modules read the clock through their own ``_utc_now``, so both are
    patched: the endpoint must not depend on wall time for either the link window
    or the lockout expiry.
    """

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
    status: InvitationStatus = InvitationStatus.PENDING,
    expires_at: datetime | None = None,
) -> tuple[ExamInvitation, str]:
    raw = generate_invitation_token()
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


def seed(db: Session, **candidate_kwargs):
    """One published exam, one candidate, one pending invitation."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db, **candidate_kwargs)
    invitation, raw = make_invitation(db, exam, candidate)
    db.commit()
    return exam, candidate, invitation, raw


def post(client: TestClient, token: str, **body):
    return client.post(ENDPOINT, json={"token": token, **body})


def reload_invitation(db: Session, invitation_id: int) -> ExamInvitation:
    db.expire_all()
    invitation = db.get(ExamInvitation, invitation_id)
    assert invitation is not None
    return invitation


# ---------------------------------------------------------------------------
# Successful verification
# ---------------------------------------------------------------------------


def test_matching_email_and_phone_verifies(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = post(
        client, raw, email="sara@example.com", phone="+989121234567"
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "Verified"}


def test_email_only_candidate_verifies_with_the_registered_email(client, db):
    exam, candidate, invitation, raw = seed(db, phone=None)

    response = post(client, raw, email="sara@example.com")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Verified"}


def test_phone_only_candidate_verifies_with_the_registered_phone(client, db):
    exam, candidate, invitation, raw = seed(db, email=None)

    response = post(client, raw, phone="+989121234567")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Verified"}


def test_email_is_compared_case_insensitively(client, db):
    """FR-12: email comparison ignores letter case."""

    exam, candidate, invitation, raw = seed(db)

    response = post(
        client, raw, email="SARA@Example.COM", phone="+989121234567"
    )

    assert response.json() == {"outcome": "Verified"}


def test_national_phone_with_explicit_region_verifies(client, db):
    """A national-format number is accepted when the region is supplied."""

    exam, candidate, invitation, raw = seed(db)

    response = post(
        client,
        raw,
        email="sara@example.com",
        phone="09121234567",
        phone_region="IR",
    )

    assert response.json() == {"outcome": "Verified"}


def test_national_phone_without_region_is_a_client_error(client, db):
    """No country is guessed, matching the Issue #87 contract."""

    exam, candidate, invitation, raw = seed(db)

    response = post(client, raw, email="sara@example.com", phone="09121234567")

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid identity verification input"}


def test_same_candidate_verifies_through_two_invitations(client, db):
    """Candidate identity is global; the invitation scopes the attempt."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    _, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    _, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    first = post(client, raw_one, email="sara@example.com", phone="+989121234567")
    second = post(client, raw_two, email="sara@example.com", phone="+989121234567")

    assert first.json() == {"outcome": "Verified"}
    assert second.json() == {"outcome": "Verified"}


# ---------------------------------------------------------------------------
# Mismatches
# ---------------------------------------------------------------------------


def test_wrong_email_is_a_generic_mismatch(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = post(
        client, raw, email="wrong@example.com", phone="+989121234567"
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "Mismatch"}


def test_wrong_phone_is_a_generic_mismatch(client, db):
    exam, candidate, invitation, raw = seed(db)

    response = post(client, raw, email="sara@example.com", phone="+989351112233")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Mismatch"}


def test_both_registered_identifiers_allow_either_one_alone(client, db):
    """A candidate with both on record can sign in with email alone or phone alone."""

    exam, candidate, invitation, raw = seed(db)

    only_email = post(client, raw, email="sara@example.com")
    only_phone = post(client, raw, phone="+989121234567")

    assert only_email.json() == {"outcome": "Verified"}
    assert only_phone.json() == {"outcome": "Verified"}


def test_both_registered_identifiers_reject_a_single_wrong_one(client, db):
    """Submitting both when both are registered requires both to be correct."""

    exam, candidate, invitation, raw = seed(db)

    wrong_email = post(client, raw, email="wrong@example.com", phone="+989121234567")
    wrong_phone = post(client, raw, email="sara@example.com", phone="+989351112233")
    both_wrong = post(client, raw, email="wrong@example.com", phone="+989351112233")

    assert wrong_email.json() == {"outcome": "Mismatch"}
    assert wrong_phone.json() == {"outcome": "Mismatch"}
    assert both_wrong.json() == {"outcome": "Mismatch"}


def test_dual_identifier_candidate_rejects_a_wrong_single_identifier(client, db):
    """A wrong email alone or a wrong phone alone cannot verify."""

    exam, candidate, invitation, raw = seed(db)

    assert post(client, raw, email="wrong@example.com").json() == {
        "outcome": "Mismatch"
    }
    assert post(client, raw, phone="+989351112233").json() == {
        "outcome": "Mismatch"
    }


def test_national_and_international_phone_are_equivalent_for_a_dual_candidate(
    client, db
):
    """A dual-identifier candidate verifies with either phone format alone."""

    exam, candidate, invitation, raw = seed(db)

    national = post(client, raw, phone="09121234567", phone_region="IR")
    international = post(client, raw, phone="+989121234567")

    assert national.json() == {"outcome": "Verified"}
    assert international.json() == {"outcome": "Verified"}


def test_wrong_email_and_wrong_phone_are_indistinguishable(client, db):
    """FR-12: the response never says which field was wrong."""

    exam, candidate, invitation, raw = seed(db)

    wrong_email = post(client, raw, email="wrong@example.com", phone="+989121234567")
    wrong_phone = post(client, raw, email="sara@example.com", phone="+989351112233")
    both_wrong = post(client, raw, email="wrong@example.com", phone="+989351112233")

    assert wrong_email.json() == wrong_phone.json() == both_wrong.json()
    assert wrong_email.json() == {"outcome": "Mismatch"}


# ---------------------------------------------------------------------------
# Invalid and unusable invitations
# ---------------------------------------------------------------------------


def test_unknown_token_is_a_generic_mismatch(client, db):
    """Section 9: an invalid link looks the same whether a candidate exists."""

    seed(db)

    response = post(client, generate_invitation_token(), email="sara@example.com")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Mismatch"}


def test_expired_invitation_is_a_generic_mismatch(client, db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, expires_at=NOW - timedelta(hours=1)
    )
    db.commit()

    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.json() == {"outcome": "Mismatch"}


def test_not_yet_active_exam_is_a_generic_mismatch(client, db):
    hr = make_hr(db)
    exam = make_exam(
        db, hr, available_from=NOW + DAY, available_until=NOW + 2 * DAY
    )
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, expires_at=NOW + 2 * DAY
    )
    db.commit()

    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.json() == {"outcome": "Mismatch"}


def test_cancelled_invitation_is_a_generic_mismatch(client, db):
    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, status=InvitationStatus.CANCELLED
    )
    db.commit()

    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.json() == {"outcome": "Mismatch"}


def test_unusable_invitation_does_not_consume_a_failed_attempt(client, db):
    """Section 5.2 puts the window check before identity; it is not a guess."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    candidate = make_candidate(db)
    invitation, raw = make_invitation(
        db, exam, candidate, expires_at=NOW - timedelta(hours=1)
    )
    db.commit()

    for _ in range(6):
        post(client, raw, email="wrong@example.com", phone="+989351112233")

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


# ---------------------------------------------------------------------------
# Lockout through the endpoint
# ---------------------------------------------------------------------------


def fail_five_times(client, raw):
    for _ in range(5):
        response = post(client, raw, email="wrong@example.com", phone="+989351112233")
    return response


def test_five_failures_lock_for_exactly_900_seconds(client, db, clock):
    """FR-11: five failed matches lock the link for fifteen minutes."""

    exam, candidate, invitation, raw = seed(db)

    response = fail_five_times(client, raw)

    assert response.json() == {"outcome": "Locked", "retry_after_seconds": 900}
    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 5
    assert persisted.identity_locked_until is not None
    assert persisted.identity_locked_until.replace(tzinfo=timezone.utc) == (
        NOW + timedelta(seconds=900)
    )


def test_active_lockout_rejects_correct_credentials(client, db, clock):
    """The lock closes the link, so a correct match cannot start it either."""

    exam, candidate, invitation, raw = seed(db)
    fail_five_times(client, raw)

    clock["now"] = NOW + timedelta(minutes=1)
    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Locked", "retry_after_seconds": 840}


def test_lockout_expires_after_900_seconds(client, db, clock):
    exam, candidate, invitation, raw = seed(db)
    fail_five_times(client, raw)

    clock["now"] = NOW + timedelta(seconds=899)
    still_locked = post(client, raw, email="sara@example.com", phone="+989121234567")
    assert still_locked.json() == {"outcome": "Locked", "retry_after_seconds": 1}

    clock["now"] = NOW + timedelta(seconds=900)
    after = post(client, raw, email="sara@example.com", phone="+989121234567")
    assert after.json() == {"outcome": "Verified"}


def test_success_resets_the_failure_counter_through_the_endpoint(client, db):
    exam, candidate, invitation, raw = seed(db)

    for _ in range(4):
        post(client, raw, email="wrong@example.com", phone="+989351112233")
    assert reload_invitation(db, invitation.id).failed_identity_attempts == 4

    post(client, raw, email="sara@example.com", phone="+989121234567")

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_lockout_is_scoped_to_one_invitation(client, db):
    """A locked invitation must not lock the same candidate's other invitation."""

    hr = make_hr(db)
    exam_one = make_exam(db, hr, exam_id=1, name="Backend Exam")
    exam_two = make_exam(db, hr, exam_id=2, name="Frontend Exam")
    candidate = make_candidate(db)
    inv_one, raw_one = make_invitation(db, exam_one, candidate, invitation_id=1)
    inv_two, raw_two = make_invitation(db, exam_two, candidate, invitation_id=2)
    db.commit()

    fail_five_times(client, raw_one)

    blocked = post(client, raw_one, email="sara@example.com", phone="+989121234567")
    allowed = post(client, raw_two, email="sara@example.com", phone="+989121234567")

    assert blocked.json() == {"outcome": "Locked", "retry_after_seconds": 900}
    assert allowed.json() == {"outcome": "Verified"}
    assert reload_invitation(db, inv_one.id).failed_identity_attempts == 5
    assert reload_invitation(db, inv_two.id).failed_identity_attempts == 0


# ---------------------------------------------------------------------------
# No attempt creation, no state mutation beyond the counter
# ---------------------------------------------------------------------------


def test_verification_creates_no_assessment_attempt(client, db):
    exam, candidate, invitation, raw = seed(db)

    post(client, raw, email="sara@example.com", phone="+989121234567")
    fail_five_times(client, raw)

    assert db.scalars(select(AssessmentAttempt)).all() == []


def test_verification_does_not_change_invitation_status(client, db):
    """FR-11: the invitation stays Not Started, including during a lock."""

    exam, candidate, invitation, raw = seed(db)

    post(client, raw, email="sara@example.com", phone="+989121234567")
    fail_five_times(client, raw)

    assert reload_invitation(db, invitation.id).status is InvitationStatus.PENDING


def test_verification_does_not_change_candidate_contact_details(client, db):
    exam, candidate, invitation, raw = seed(db)

    post(client, raw, email="sara@example.com", phone="+989121234567")

    db.expire_all()
    persisted = db.get(Candidate, candidate.id)
    assert persisted is not None
    assert (persisted.email, persisted.phone) == (
        "sara@example.com", "+989121234567"
    )


# ---------------------------------------------------------------------------
# Candidate selectors are refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"candidate_id": 2},
        {"candidate_code": "CAND-0001"},
        {"exam_id": 2},
        {"invitation_id": 2},
        {"outcome": "Verified"},
    ],
)
def test_candidate_and_exam_selectors_are_rejected(client, db, extra):
    """The token is the only credential; no other selector is accepted."""

    exam, candidate, invitation, raw = seed(db)

    response = client.post(
        ENDPOINT,
        json={"token": raw, "email": "sara@example.com", **extra},
    )

    assert response.status_code == 422
    assert raw not in response.text


def test_verification_cannot_be_redirected_to_another_candidate(client, db):
    """A second candidate's details must not verify against the first's token."""

    hr = make_hr(db)
    exam = make_exam(db, hr)
    first = make_candidate(db, candidate_id=1)
    second = make_candidate(
        db,
        candidate_id=2,
        first_name="Reza",
        last_name="Karimi",
        email="reza@example.com",
        phone="+989351112233",
    )
    invitation, raw = make_invitation(db, exam, first)
    db.commit()

    response = post(client, raw, email="reza@example.com", phone="+989351112233")

    assert response.json() == {"outcome": "Mismatch"}


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_verification_never_returns_exam_questions_images_or_answer_keys(client, db):
    """The real endpoint stays minimal even when protected exam data exists."""

    exam, candidate, invitation, raw = seed(db)
    question = ExamQuestion(
        exam_invitation_id=invitation.id,
        text="PRIVATE QUESTION CONTENT",
        score=91,
        image_reference="private/exam-1/question-1.png",
    )
    db.add(question)
    db.flush()
    db.add(
        ExamQuestionOption(
            exam_invitation_id=invitation.id,
            exam_question_id=question.id,
            text="PRIVATE ANSWER KEY OPTION",
            is_correct=True,
            position=1,
        )
    )
    db.commit()

    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.status_code == 200
    assert response.json() == {"outcome": "Verified"}
    for protected in (
        "PRIVATE QUESTION CONTENT",
        "PRIVATE ANSWER KEY OPTION",
        "private/exam-1/question-1.png",
        "91",
    ):
        assert protected not in response.text


def test_response_contains_only_the_generic_outcome(client, db):
    """No counter, candidate id, or contact value is returned.

    The lockout response additionally carries the server-computed remaining
    duration; nothing else is added for it either.
    """

    exam, candidate, invitation, raw = seed(db)

    verified = post(client, raw, email="sara@example.com", phone="+989121234567")
    assert set(verified.json()) == {"outcome"}

    fail_five_times(client, raw)
    locked = post(client, raw, email="sara@example.com", phone="+989121234567")
    assert set(locked.json()) == {"outcome", "retry_after_seconds"}
    assert locked.json()["outcome"] == "Locked"
    assert locked.json()["retry_after_seconds"] == 900

    for response in (verified, locked):
        body = response.text.lower()
        for marker in (*SECRET_MARKERS, "attempt", "counter",
                       "candidate", "invitation", "token", "locked_until"):
            assert marker.lower() not in body


def test_token_never_appears_in_a_response(client, db):
    exam, candidate, invitation, raw = seed(db)

    responses = [
        post(client, raw, email="sara@example.com", phone="+989121234567"),
        post(client, raw, email="wrong@example.com", phone="+989351112233"),
        post(client, generate_invitation_token(), email="sara@example.com"),
    ]

    for response in responses:
        assert raw not in response.text


def test_malformed_token_is_a_generic_mismatch(client, db):
    """A malformed token is just an invalid link, not a distinct outcome.

    The Issue #85 service resolves the token shape and returns ``INVALID_TOKEN``
    before any contact comparison, so the endpoint answers 200 with the same
    generic outcome an unknown token produces. That is deliberate: section 9
    requires an invalid link to look identical whether or not a candidate exists,
    and a 400 for "malformed" versus 200 for "unknown" would separate the two.

    The submitted credential is still never echoed.
    """

    seed(db)

    for secret in ("short", "a" * 600, "A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6"):
        response = post(client, secret, email="sara@example.com")
        assert response.status_code == 200
        assert response.json() == {"outcome": "Mismatch"}
        assert secret not in response.text


def test_malformed_token_does_not_consume_a_failed_attempt(client, db):
    """A token the candidate cannot even have been issued is not a guess."""

    exam, candidate, invitation, raw = seed(db)

    for _ in range(6):
        post(client, "short", email="wrong@example.com", phone="+989351112233")

    persisted = reload_invitation(db, invitation.id)
    assert persisted.failed_identity_attempts == 0
    assert persisted.identity_locked_until is None


def test_non_string_token_never_appears_in_a_response(client, db):
    seed(db)

    response = client.post(
        ENDPOINT,
        json={"token": {"private": "do-not-echo-this"}, "email": "sara@example.com"},
    )

    assert response.status_code == 200
    assert response.json() == {"outcome": "Mismatch"}
    assert "do-not-echo-this" not in response.text


def test_no_sensitive_data_is_logged(client, db, caplog):
    """NFR-08: logs never carry the token or the submitted contact details."""

    exam, candidate, invitation, raw = seed(db)

    with caplog.at_level(logging.DEBUG):
        post(client, raw, email="sara@example.com", phone="+989121234567")
        post(client, raw, email="wrong@example.com", phone="+989351112233")
        fail_five_times(client, raw)

    rendered = caplog.text
    assert raw not in rendered
    for marker in SECRET_MARKERS:
        assert marker not in rendered


# ---------------------------------------------------------------------------
# Transaction boundary
# ---------------------------------------------------------------------------


def test_failed_attempt_is_persisted_by_the_route_commit(client, db):
    """The counter must survive the request, not just the in-memory session."""

    exam, candidate, invitation, raw = seed(db)

    post(client, raw, email="wrong@example.com", phone="+989351112233")

    assert reload_invitation(db, invitation.id).failed_identity_attempts == 1


def test_input_error_does_not_consume_a_failed_attempt(client, db):
    exam, candidate, invitation, raw = seed(db)

    post(client, raw, email="sara@example.com", phone="09121234567")

    assert reload_invitation(db, invitation.id).failed_identity_attempts == 0


def test_database_failure_returns_a_generic_500(client, db, monkeypatch):
    """A persistence failure must not expose internals or leak the token."""

    exam, candidate, invitation, raw = seed(db)

    def explode(*args, **kwargs):
        raise OperationalError("COMMIT", {}, Exception("simulated database failure"))

    monkeypatch.setattr(db, "commit", explode)

    response = post(client, raw, email="sara@example.com", phone="+989121234567")

    assert response.status_code == 500
    assert response.json() == {
        "detail": "Identity verification could not be completed"
    }
    assert raw not in response.text
    assert "simulated" not in response.text
    assert "COMMIT" not in response.text


def test_unexpected_failure_propagates_rather_than_becoming_a_500(
    client, db, monkeypatch
):
    """Only database failures are translated; a defect is not disguised as one.

    This matches the convention in the exam routes: an unrecognized exception
    propagates unchanged so the server's own error handling decides, and the
    rollback still runs first.
    """

    exam, candidate, invitation, raw = seed(db)

    def explode(*args, **kwargs):
        raise RuntimeError("simulated defect")

    monkeypatch.setattr(db, "commit", explode)

    with pytest.raises(RuntimeError):
        post(client, raw, email="sara@example.com", phone="+989121234567")
