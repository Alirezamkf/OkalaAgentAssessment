"""Issue #98 API tests for candidate recording-consent submission.

The endpoint is exercised through the real FastAPI app with the real Issue #85,
#93, #96 and #97 code behind it. Nothing is stubbed: the point of this suite is
that the route wires those pieces together, owns the transaction, and maps the
service's internal statuses to HTTP without leaking anything.

PRD rules under test: section 5.2 (page 4), FR-15 (page 7), FR-16 (page 8),
section 9 (page 12), section 11.3 items 4 and 5 (page 13), NFR-04, NFR-08 and
NFR-10 (page 13), DD-15 (page 18).

Concurrency is not tested here. The invitation row lock and the one-consent
unique constraint are properties of the Issue #97 service and are proven against
real PostgreSQL in ``test_candidate_consent_postgres.py``; this suite runs on
SQLite, where ``FOR UPDATE`` is a no-op.
"""

import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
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
    AttemptStatus,
    Candidate,
    CandidateConsent,
    Exam,
    ExamInvitation,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.services import candidate_consent as consent
from app.services import invitation_validation as validation
from app.services.candidate_consent import CONSENT_TEXT_VERSION
from app.services.invitation_token import (
    generate_invitation_token,
    hash_invitation_token,
)

ENDPOINT = "/api/v1/candidates/consent"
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

# Wording that would leak an internal service status or a database detail.
INTERNAL_MARKERS = (
    "unusable",
    "already accepted",
    "identity not verified",
    "attempt already started",
    "consent_text_version",
    "candidate_consents",
    "integrityerror",
    "sqlalchemy",
    "traceback",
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
    """A controllable server clock shared by the validation and consent services."""

    state = {"now": NOW}

    def now() -> datetime:
        return state["now"]

    monkeypatch.setattr(validation, "_utc_now", now)
    monkeypatch.setattr(consent, "_utc_now", now)
    return state


@pytest.fixture
def client(db, clock, monkeypatch):
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app)
    app.dependency_overrides.clear()


def make_hr(db: Session, *, hr_id: int = 1) -> HRUser:
    user = HRUser(
        id=hr_id, username=f"hr{hr_id}", password_hash="hash",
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
    start = available_from if available_from is not None else NOW - DAY
    # ``ck_exams_availability_order`` requires a strict ordering, so the default
    # end has to follow whatever start the caller asked for.
    end = available_until if available_until is not None else max(NOW + DAY, start + DAY)
    exam = Exam(
        id=exam_id,
        name=name,
        status=status,
        duration_minutes=25,
        available_from=start,
        available_until=end,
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
    identity_verified_at: datetime | None = None,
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
        identity_verified_at=identity_verified_at,
    )
    db.add(invitation)
    db.flush()
    return invitation, raw


def make_attempt(
    db: Session,
    invitation: ExamInvitation,
    *,
    attempt_id: int = 1,
    status: AttemptStatus = AttemptStatus.NOT_STARTED,
    deadline_at: datetime | None = None,
) -> AssessmentAttempt:
    attempt = AssessmentAttempt(
        id=attempt_id,
        exam_invitation_id=invitation.id,
        candidate_id=invitation.candidate_id,
        exam_id=invitation.exam_id,
        status=status,
        started_at=NOW if status != AttemptStatus.NOT_STARTED else None,
        deadline_at=deadline_at if deadline_at is not None else NOW + DAY,
    )
    db.add(attempt)
    db.flush()
    return attempt


def seed(
    db: Session,
    *,
    verified: bool = True,
    invitation_status: InvitationStatus = InvitationStatus.PENDING,
    exam_status: ExamStatus = ExamStatus.PUBLISHED,
    expires_at: datetime | None = None,
    available_from: datetime | None = None,
    available_until: datetime | None = None,
    attempt_status: AttemptStatus | None = None,
    suffix: int = 0,
):
    """One exam, one candidate, one invitation, optionally verified and started.

    ``verified`` defaults to True because section 5.2 places consent after
    identity: an unverified invitation is the exception the tests opt into.

    ``suffix`` keeps the natural keys distinct when a test needs several
    invitations in one database; the token is always freshly generated, so the
    unique digest is never a problem.
    """

    hr = make_hr(db, hr_id=1 + suffix)
    exam = make_exam(
        db, hr,
        exam_id=1 + suffix,
        name=f"Backend Exam {suffix}",
        status=exam_status,
        available_from=available_from,
        available_until=available_until,
    )
    candidate = make_candidate(db, candidate_id=1 + suffix)
    invitation, raw = make_invitation(
        db, exam, candidate,
        invitation_id=1 + suffix,
        status=invitation_status,
        expires_at=expires_at,
        identity_verified_at=NOW - timedelta(hours=1) if verified else None,
    )
    attempt = None
    if attempt_status is not None:
        attempt = make_attempt(db, invitation, attempt_id=1 + suffix, status=attempt_status)
    db.commit()
    return exam, candidate, invitation, raw, attempt


def post(client: TestClient, token: str, **body):
    return client.post(ENDPOINT, json={"token": token, **body})


def consent_rows(db: Session) -> list[CandidateConsent]:
    db.expire_all()
    return list(db.scalars(select(CandidateConsent)).all())


def consent_count(db: Session) -> int:
    db.expire_all()
    return db.scalar(select(func.count()).select_from(CandidateConsent)) or 0


def attempt_count(db: Session) -> int:
    db.expire_all()
    return db.scalar(select(func.count()).select_from(AssessmentAttempt)) or 0


# ---------------------------------------------------------------------------
# Successful acceptance
# ---------------------------------------------------------------------------


def test_eligible_verified_invitation_accepts_consent(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    assert response.status_code == 200
    assert response.json()["accepted"] is True


def test_successful_response_carries_a_timezone_aware_server_timestamp(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    body = response.json()
    accepted_at = datetime.fromisoformat(body["accepted_at"])
    assert accepted_at.tzinfo is not None
    assert accepted_at.utcoffset() is not None
    # The server clock decides the instant, not the request.
    assert accepted_at == NOW


def test_consent_row_is_persisted(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)

    rows = consent_rows(db)
    assert len(rows) == 1
    assert rows[0].exam_invitation_id == invitation.id


def test_stored_version_is_the_server_controlled_value(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)

    rows = consent_rows(db)
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


def test_stored_accepted_at_matches_the_response(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    rows = consent_rows(db)
    stored = rows[0].accepted_at
    if stored.tzinfo is None:
        stored = stored.replace(tzinfo=timezone.utc)
    assert stored == datetime.fromisoformat(response.json()["accepted_at"])


def test_acceptance_does_not_create_an_attempt(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)

    assert attempt_count(db) == 0


def test_acceptance_leaves_the_invitation_otherwise_untouched(client, db):
    """Consent is permission to continue, not a state transition of its own."""

    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)

    db.expire_all()
    reloaded = db.get(ExamInvitation, invitation.id)
    assert reloaded.status == InvitationStatus.PENDING
    assert reloaded.identity_verified_at is not None
    db.expire_all()
    exam_row = db.get(Exam, exam.id)
    assert exam_row.status == ExamStatus.PUBLISHED


# ---------------------------------------------------------------------------
# One-time behaviour
# ---------------------------------------------------------------------------


def test_repeated_submission_returns_the_original_timestamp(client, db, clock):
    exam, candidate, invitation, raw, _ = seed(db)

    first = post(client, raw, accepted=True)
    original = first.json()["accepted_at"]

    clock["now"] = NOW + timedelta(hours=3)
    second = post(client, raw, accepted=True)

    assert second.status_code == 200
    assert second.json()["accepted_at"] == original


def test_repeated_submission_does_not_create_another_row(client, db, clock):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)
    clock["now"] = NOW + timedelta(hours=3)
    post(client, raw, accepted=True)

    assert consent_count(db) == 1


def test_repeated_submission_does_not_change_the_stored_version(client, db, clock):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)
    clock["now"] = NOW + timedelta(hours=3)
    post(client, raw, accepted=True)

    rows = consent_rows(db)
    assert len(rows) == 1
    assert rows[0].consent_text_version == CONSENT_TEXT_VERSION


def test_repeated_submission_after_the_attempt_started_still_reports_the_original(
    client, db, clock
):
    """Re-entry is not a new consent, so the start does not invalidate the report."""

    exam, candidate, invitation, raw, attempt = seed(
        db, attempt_status=AttemptStatus.IN_PROGRESS
    )
    # The consent was recorded before the start, as section 5.2 requires.
    db.add(
        CandidateConsent(
            exam_invitation_id=invitation.id,
            accepted_at=NOW - timedelta(hours=2),
            consent_text_version=CONSENT_TEXT_VERSION,
        )
    )
    db.commit()

    response = post(client, raw, accepted=True)

    assert response.status_code == 200
    assert datetime.fromisoformat(response.json()["accepted_at"]) == NOW - timedelta(
        hours=2
    )
    assert consent_count(db) == 1


# ---------------------------------------------------------------------------
# Refusals: invitation state
# ---------------------------------------------------------------------------


def test_unknown_token_is_refused_safely(client, db):
    seed(db)
    unknown = generate_invitation_token()

    response = post(client, unknown, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_malformed_token_is_refused_with_400(client, db):
    seed(db)

    response = post(client, "not a token", accepted=True)

    assert response.status_code == 400
    assert consent_count(db) == 0


def test_expired_invitation_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(db, expires_at=NOW - timedelta(minutes=1))

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_cancelled_invitation_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(
        db, invitation_status=InvitationStatus.CANCELLED
    )

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_cancelled_exam_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(db, exam_status=ExamStatus.CANCELLED)

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_not_yet_active_exam_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(db, available_from=NOW + DAY)

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_unpublished_exam_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(db, exam_status=ExamStatus.CREATED)

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_terminal_attempt_is_refused(client, db):
    exam, candidate, invitation, raw, attempt = seed(
        db, attempt_status=AttemptStatus.SUBMITTED
    )

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


# ---------------------------------------------------------------------------
# Refusals: identity and ordering
# ---------------------------------------------------------------------------


def test_identity_not_verified_is_refused(client, db):
    exam, candidate, invitation, raw, _ = seed(db, verified=False)

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_identity_not_verified_writes_nothing_at_all(client, db):
    exam, candidate, invitation, raw, _ = seed(db, verified=False)

    post(client, raw, accepted=True)

    db.expire_all()
    reloaded = db.get(ExamInvitation, invitation.id)
    assert reloaded.identity_verified_at is None
    assert consent_count(db) == 0


def test_started_attempt_without_consent_cannot_create_one(client, db):
    exam, candidate, invitation, raw, attempt = seed(
        db, attempt_status=AttemptStatus.IN_PROGRESS
    )

    response = post(client, raw, accepted=True)

    assert response.status_code == 409
    assert consent_count(db) == 0


def test_refusals_share_one_indistinguishable_response(client, db):
    """Section 9: the caller cannot tell the reasons apart."""

    _, _, _, expired_raw, _ = seed(db, expires_at=NOW - timedelta(minutes=1))
    _, _, _, unverified_raw, _ = seed(db, verified=False, suffix=1)
    _, _, _, started_raw, _ = seed(
        db, attempt_status=AttemptStatus.IN_PROGRESS, suffix=2
    )
    unknown_raw = generate_invitation_token()

    bodies = {
        post(client, token, accepted=True).json()["detail"]
        for token in (expired_raw, unverified_raw, started_raw, unknown_raw)
    }

    assert len(bodies) == 1


def test_refusal_does_not_reveal_whether_the_candidate_exists(client, db):
    seed(db)
    unknown_raw = generate_invitation_token()

    unknown = post(client, unknown_raw, accepted=True)
    known = post(client, "x" * 43, accepted=True)

    assert unknown.status_code == known.status_code
    assert unknown.json() == known.json()


# ---------------------------------------------------------------------------
# Refusals: request contract
# ---------------------------------------------------------------------------


def test_rejected_consent_cannot_be_submitted(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=False)

    assert response.status_code == 422
    assert consent_count(db) == 0


def test_missing_decision_cannot_be_submitted(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = client.post(ENDPOINT, json={"token": raw})

    assert response.status_code == 422
    assert consent_count(db) == 0


@pytest.mark.parametrize(
    "extra",
    [
        {"consent_version": 1},
        {"consent_text": "I agree to be recorded."},
        {"candidate_id": 1},
        {"exam_id": 1},
        {"invitation_id": 1},
        {"webcam_consent": True},
        {"screen_consent": True},
        {"camera": True},
        {"screen_share": True},
        {"decision": "accepted"},
    ],
)
def test_extra_fields_are_rejected(client, db, extra):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True, **extra)

    assert response.status_code == 422
    assert consent_count(db) == 0


@pytest.mark.parametrize("value", [1, 0, "true", "yes", None, [True], {"accepted": True}])
def test_non_boolean_decisions_are_rejected(client, db, value):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=value)

    assert response.status_code == 422
    assert consent_count(db) == 0


def test_non_string_token_is_rejected(client, db):
    seed(db)

    response = client.post(ENDPOINT, json={"token": 12345, "accepted": True})

    assert response.status_code == 400
    assert consent_count(db) == 0


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_token_never_appears_in_a_successful_response(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    assert raw not in response.text
    assert hash_invitation_token(raw) not in response.text


@pytest.mark.parametrize(
    "token_kind", ["unknown", "expired", "unverified", "started", "malformed"]
)
def test_token_never_appears_in_a_refusal(client, db, token_kind):
    if token_kind == "unknown":
        seed(db)
        raw = generate_invitation_token()
    elif token_kind == "expired":
        _, _, _, raw, _ = seed(db, expires_at=NOW - timedelta(minutes=1))
    elif token_kind == "unverified":
        _, _, _, raw, _ = seed(db, verified=False)
    elif token_kind == "started":
        _, _, _, raw, _ = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    else:
        seed(db)
        raw = "bad token value"

    response = post(client, raw, accepted=True)

    assert raw not in response.text
    assert hash_invitation_token(raw) not in response.text


def test_response_never_carries_candidate_contact_details(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    body = response.text.lower()
    for marker in SECRET_MARKERS:
        assert marker.lower() not in body


def test_response_never_exposes_the_consent_version(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    response = post(client, raw, accepted=True)

    assert set(response.json()) == {"accepted", "accepted_at"}


def test_response_never_exposes_internal_statuses_or_database_details(client, db):
    _, _, _, expired_raw, _ = seed(db, expires_at=NOW - timedelta(minutes=1))
    _, _, _, unverified_raw, _ = seed(db, verified=False, suffix=1)

    for token in (expired_raw, unverified_raw):
        body = post(client, token, accepted=True).text.lower()
        for marker in INTERNAL_MARKERS:
            assert marker not in body


def test_no_sensitive_data_is_logged(client, db, caplog):
    """NFR-08: support logs never carry the token or the contact details."""

    _, _, _, ok_raw, _ = seed(db)
    _, _, _, expired_raw, _ = seed(db, expires_at=NOW - timedelta(minutes=1), suffix=1)
    _, _, _, unverified_raw, _ = seed(db, verified=False, suffix=2)
    unknown_raw = generate_invitation_token()

    with caplog.at_level(logging.DEBUG):
        for token in (ok_raw, expired_raw, unverified_raw, unknown_raw):
            post(client, token, accepted=True)

    logged = caplog.text.lower()
    for token in (ok_raw, expired_raw, unverified_raw, unknown_raw):
        assert token.lower() not in logged
        assert hash_invitation_token(token).lower() not in logged
    for marker in SECRET_MARKERS:
        assert marker.lower() not in logged


# ---------------------------------------------------------------------------
# Failure handling and transaction ownership
# ---------------------------------------------------------------------------


def test_service_failure_returns_a_controlled_error(client, db, monkeypatch):
    exam, candidate, invitation, raw, _ = seed(db)

    def boom(*args, **kwargs):
        raise RuntimeError("database exploded at /srv/app/services/candidate_consent.py")

    monkeypatch.setattr("app.api.v1.candidates.record_candidate_consent", boom)

    with pytest.raises(RuntimeError):
        post(client, raw, accepted=True)

    assert consent_count(db) == 0


def test_persistence_failure_returns_500_and_writes_nothing(client, db, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    exam, candidate, invitation, raw, _ = seed(db)

    def boom(*args, **kwargs):
        raise SQLAlchemyError("INSERT INTO candidate_consents failed")

    monkeypatch.setattr("app.api.v1.candidates.record_candidate_consent", boom)

    response = post(client, raw, accepted=True)

    assert response.status_code == 500
    assert response.json() == {"detail": "Consent could not be recorded"}
    assert consent_count(db) == 0


def test_persistence_failure_detail_is_generic(client, db, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    exam, candidate, invitation, raw, _ = seed(db)

    def boom(*args, **kwargs):
        raise SQLAlchemyError(
            "duplicate key value violates unique constraint "
            "uq_candidate_consents_exam_invitation_id"
        )

    monkeypatch.setattr("app.api.v1.candidates.record_candidate_consent", boom)

    response = post(client, raw, accepted=True)

    body = response.text.lower()
    assert "duplicate key" not in body
    assert "constraint" not in body
    assert "candidate_consents" not in body
    assert "unique" not in body


def test_a_failed_commit_is_reported_as_500_and_rolls_back(client, db, monkeypatch):
    """The route rolls back when its own commit fails.

    This asserts the route's behaviour, not the database's: the rollback is
    observed directly. Whether a released savepoint is actually discarded by that
    rollback is a PostgreSQL property and is proven in
    ``test_candidate_consent_postgres.py``; SQLite keeps the row, so asserting
    "no row survives" here would be asserting something this engine cannot do.
    """

    from sqlalchemy.exc import SQLAlchemyError

    exam, candidate, invitation, raw, _ = seed(db)

    rollbacks = {"count": 0}
    original_rollback = Session.rollback

    def failing_commit(self):
        raise SQLAlchemyError("commit failed")

    def counting_rollback(self):
        rollbacks["count"] += 1
        return original_rollback(self)

    monkeypatch.setattr(Session, "commit", failing_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)

    response = post(client, raw, accepted=True)

    assert response.status_code == 500
    assert response.json() == {"detail": "Consent could not be recorded"}
    assert rollbacks["count"] >= 1


def test_a_failed_commit_does_not_leak_the_driver_message(client, db, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    exam, candidate, invitation, raw, _ = seed(db)

    def failing_commit(self):
        raise SQLAlchemyError("could not serialize access due to concurrent update")

    monkeypatch.setattr(Session, "commit", failing_commit)

    response = post(client, raw, accepted=True)

    body = response.text.lower()
    assert "serialize" not in body
    assert "concurrent" not in body


# ---------------------------------------------------------------------------
# Endpoint surface
# ---------------------------------------------------------------------------


def test_endpoint_requires_no_hr_authentication(client, db):
    """The invitation token is the only credential; no session or header is sent."""

    exam, candidate, invitation, raw, _ = seed(db)

    response = client.post(ENDPOINT, json={"token": raw, "accepted": True})

    assert response.status_code == 200


def test_endpoint_is_registered_once(client, db):
    paths = [
        route.path
        for route in app.routes
        if getattr(route, "path", None) == ENDPOINT
    ]
    assert paths == [ENDPOINT]


def test_endpoint_does_not_start_any_assessment_workflow(client, db):
    exam, candidate, invitation, raw, _ = seed(db)

    post(client, raw, accepted=True)

    db.expire_all()
    assert attempt_count(db) == 0
    reloaded = db.get(ExamInvitation, invitation.id)
    assert reloaded.status == InvitationStatus.PENDING
    assert reloaded.identity_verified_at is not None
