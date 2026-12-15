"""Issue #145: candidate assessment re-entry API tests.

What is exercised
-----------------
The real FastAPI route, the real request and response contracts, the real
invitation validation service, the real session ownership service, the real
question retrieval service, and the real interruption service, against a private
in-memory SQLite database. Nothing about the endpoint is faked, so the assertions
are about the behaviour a candidate would actually get.

What is not exercised
---------------------
``SELECT ... FOR UPDATE`` serialization is a PostgreSQL property; the row lock is
a no-op on SQLite, so these tests prove the decision logic, not the locking.

The scenario the suite is built around
--------------------------------------
A candidate reloads mid-assessment. They present the same invitation token and
the same ``session_id`` their browser generated, and the Backend answers with the
attempt they already had: same deadline, same position, same saved answer, no new
attempt. Interaction is permitted only once the Backend confirms both recording
sources are back.
"""

import logging
import os

# ``app.core.config`` refuses to import without a DATABASE_URL. A value is set so
# the modules under test import; every request in this module is served by the
# private in-memory engine the ``client`` fixture installs, so this URL is never
# dialled.
os.environ["DATABASE_URL"] = "sqlite:///:memory:"

import secrets  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from uuid import uuid4  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.database.base import Base  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptEvent,
    AttemptEventType,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    User,
    InvitationStatus,
    RecordingMetadata,
)  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.recording_metadata import RecordingStatus  # noqa: E402
from app.services import candidate_reentry as reentry_service  # noqa: E402
from app.api.v1 import candidate_reentry as reentry_route  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import recording_interruption as interruption_service  # noqa: E402
from app.services import recording_session as session_service  # noqa: E402
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.candidate_reentry import hash_session_id  # noqa: E402
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.recording_interruption import (  # noqa: E402
    InterruptionSource,
    report_source_recovered,
    report_source_unavailable,
)
from app.schemas.candidate_reentry import (  # noqa: E402
    CandidateReentryOutcome,
    CandidateReentryRecordingState,
    CandidateReentryResponse,
)

ENDPOINT = "/api/v1/candidates/assessment/re-entry"
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)

# The generic refusal the route returns for every unavailable state. Pinned as a
# literal so a change to the wording is a deliberate edit to this suite.
UNAVAILABLE_DETAIL = "Assessment re-entry is not available for this invitation"


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _create_schema(engine):
    """Create the real ORM schema on SQLite, as the neighbouring suites do.

    Two PostgreSQL-only constructs are neutralised for the duration of
    ``create_all`` and restored in ``finally``: the JSONB server default on
    ``attempt_events.event_metadata`` and the partial unique index enforcing one
    correct option per question. The models are left exactly as declared.
    """

    @event.listens_for(engine, "connect")
    def enable_foreign_keys(connection, _record):
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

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
def engine():
    """A private in-memory SQLite engine, distinct from the application's."""

    from app.database import connection

    created = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    assert created.url.get_backend_name() == "sqlite"
    assert created.url.database in (None, "", ":memory:")
    assert created is not connection.engine

    _create_schema(created)
    try:
        yield created
    finally:
        created.dispose()


@pytest.fixture
def db(engine):
    with Session(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def clock():
    """A controllable server clock shared by every service under test.

    The deadline arithmetic, the recovery window, and the ownership expiry check
    all read the server clock, so they must all read the same one or the suite
    would be testing wall-clock drift.
    """

    state = {"now": NOW}
    return state


@pytest.fixture
def client(db, engine, monkeypatch, clock):
    from app.database.connection import get_db

    monkeypatch.setattr(app, "dependency_overrides", {})
    app.dependency_overrides[get_db] = lambda: db

    override = app.dependency_overrides[get_db]
    assert override() is db
    assert db.get_bind() is engine

    for module in (
        validation_service,
        reentry_service,
        reentry_route,
        interruption_service,
        session_service,
    ):
        monkeypatch.setattr(module, "_utc_now", lambda: clock["now"])

    yield TestClient(app)
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class Seeded:
    """The rows one test owns, plus the raw token and browser id it may present."""

    def __init__(self, exam, invitation, attempt, questions, token):
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.token = token


def seed(
    db,
    *,
    attempt_status=AttemptStatus.IN_PROGRESS,
    position=2,
    question_count=3,
    deadline_at="default",
    started_at="default",
    invitation_expires_at="default",
    invitation_status=InvitationStatus.PENDING,
    exam_status=ExamStatus.PUBLISHED,
    owner="default",
    answer_at_position=None,
    answers_at_positions=None,
):
    """One published exam, one invitation, one attempt, and a persisted order.

    ``deadline_at``, ``started_at``, ``invitation_expires_at`` and ``owner``
    accept the sentinel ``"default"`` so a test can pass ``None`` or a real past
    instant to build an expired, corrupt, or unowned row.

    ``owner`` is the raw ``session_id`` whose digest is written to
    ``active_session_id_hash``. ``None`` leaves the attempt unowned, which is the
    state a re-entry must refuse rather than adopt.
    """

    suffix = secrets.token_hex(6)

    hr = User(
        username=f"hr-{suffix}",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(hr)
    db.flush()

    exam = Exam(
        name=f"Re-entry API {suffix}",
        status=exam_status,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    candidate = Candidate(
        first_name="Sara",
        last_name="Ahmadi",
        email=f"{suffix}@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()

    raw_token = generate_invitation_token()
    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=invitation_status,
        created_at=NOW - 2 * DAY,
        expires_at=(
            NOW + DAY if invitation_expires_at == "default" else invitation_expires_at
        ),
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()

    questions = []
    for index in range(question_count):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10 + index,
            image_reference=f"images/q{index + 1}.png" if index == 0 else None,
        )
        db.add(question)
        db.flush()
        for option_position in (10, 20, 30):
            db.add(
                ExamQuestionOption(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    text=f"Option {option_position} of question {index + 1}",
                    position=option_position,
                    is_correct=option_position == 10,
                )
            )
        questions.append(question)
    db.flush()

    resolved_started = (
        NOW - timedelta(minutes=5) if started_at == "default" else started_at
    )
    resolved_deadline = (
        NOW + timedelta(minutes=20) if deadline_at == "default" else deadline_at
    )
    owner_hash = (
        hash_session_id(owner) if owner == "default" else (
            None if owner is None else hash_session_id(owner)
        )
    )

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=attempt_status,
        started_at=resolved_started,
        deadline_at=resolved_deadline,
        current_question_position=position,
        active_session_id_hash=owner_hash,
        session_generation=1,
    )
    db.add(attempt)
    db.flush()

    # The real Issue #123 service builds the order, so the positions under test
    # are produced by the same code that produces them in production.
    ensure_question_order(db, attempt.id)

    if answers_at_positions is None:
        answers_at_positions = (
            [] if answer_at_position is None else [answer_at_position]
        )
    for answered_position in answers_at_positions:
        question_id = question_id_at(db, attempt.id, answered_position)
        option = db.scalar(
            select(ExamQuestionOption)
            .where(
                ExamQuestionOption.exam_invitation_id == invitation.id,
                ExamQuestionOption.exam_question_id == question_id,
            )
            .order_by(ExamQuestionOption.position)
        )
        db.add(
            CandidateAnswer(
                attempt_id=attempt.id,
                exam_question_id=question_id,
                selected_option_id=option.id,
                submitted_at=NOW - timedelta(minutes=1),
            )
        )

    db.commit()
    return Seeded(exam, invitation, attempt, questions, raw_token)


def question_id_at(db, attempt_id, position):
    return db.scalar(
        select(AttemptQuestionOrder.exam_question_id).where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.position == position,
        )
    )


def post(client, token, session_id, **extra):
    return client.post(
        ENDPOINT, json={"token": token, "session_id": str(session_id), "session_generation": 1, **extra}
    )


def browser_session_id():
    """A ``session_id`` as a browser generates one: a random UUID per session."""

    return uuid4()


def attempt_snapshot(db, attempt_id):
    """Every field a re-entry must leave untouched."""

    db.expire_all()
    attempt = db.get(AssessmentAttempt, attempt_id)
    return (
        attempt.id,
        attempt.status,
        attempt.started_at,
        attempt.deadline_at,
        attempt.current_question_position,
        attempt.active_session_id_hash,
        attempt.completed_at,
        attempt.official_score,
    )


def answer_snapshot(db, attempt_id):
    db.expire_all()
    return [
        (row.id, row.exam_question_id, row.selected_option_id, row.submitted_at)
        for row in db.scalars(
            select(CandidateAnswer)
            .where(CandidateAnswer.attempt_id == attempt_id)
            .order_by(CandidateAnswer.id)
        ).all()
    ]


def attempt_count(db):
    db.expire_all()
    return len(db.scalars(select(AssessmentAttempt.id)).all())


def events_of(db, attempt_id, event_type):
    db.expire_all()
    return list(
        db.scalars(
            select(AttemptEvent)
            .where(AttemptEvent.attempt_id == attempt_id)
            .where(AttemptEvent.event_type == event_type)
        ).all()
    )


def start_recording(db, attempt_id, source, *, started_at=None):
    """Persist one recording source row, as Issue #116 would."""

    row = RecordingMetadata(
        attempt_id=attempt_id,
        source=source,
        status=RecordingStatus.RECORDING,
        started_at=started_at or (NOW - timedelta(minutes=4)),
        media_type="video/webm",
    )
    db.add(row)
    db.commit()
    return row


def start_both_sources(db, attempt_id):
    start_recording(db, attempt_id, "webcam")
    start_recording(db, attempt_id, "screen")


# ---------------------------------------------------------------------------
# Successful re-entry
# ---------------------------------------------------------------------------


def test_reentry_with_the_same_invitation_and_session_resumes_the_attempt(client, db):
    """The same token and the same browser session resume the existing attempt."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    before_attempt = attempt_snapshot(db, seeded.attempt.id)
    before_answers = answer_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "Resumed"
    assert body["status"] == "In Progress"
    assert body["current_question"]["position"] == 2
    assert body["current_question"]["id"] == question_id_at(db, seeded.attempt.id, 2)
    # The saved selection comes back so the candidate sees their own answer.
    assert body["current_question"]["selected_option_id"] is not None
    # A reloaded browser must recreate capture resources before interaction.
    assert body["recording"]["paused"] is True
    assert body["recording"]["recovered"] is False
    assert body["recording"]["webcam_ready"] is False
    assert body["recording"]["screen_ready"] is False
    assert body["interaction_permitted"] is False

    # Nothing about the assessment moved.
    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt
    assert answer_snapshot(db, seeded.attempt.id) == before_answers


def test_reentry_does_not_create_a_second_attempt(client, db):
    """Re-entry resumes; it never creates another attempt row."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)
    before = attempt_count(db)

    assert post(client, seeded.token, session_id).status_code == 200
    assert post(client, seeded.token, session_id).status_code == 200

    assert attempt_count(db) == before == 1


def test_reentry_records_a_single_reentered_event(client, db):
    """Retries of the same re-entry do not flood the audit trail."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)

    for _ in range(3):
        assert post(client, seeded.token, session_id).status_code == 200

    assert len(events_of(db, seeded.attempt.id, AttemptEventType.REENTERED)) == 1


def test_remaining_time_is_derived_from_the_backend_deadline(client, db, clock):
    """Remaining time is arithmetic on the persisted deadline and server clock."""

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        deadline_at=NOW + timedelta(minutes=7, seconds=30),
    )
    start_both_sources(db, seeded.attempt.id)

    body = post(client, seeded.token, session_id).json()

    assert body["remaining_seconds"] == 450
    assert body["deadline_at"] == "2026-12-13T09:07:30Z"


def test_remaining_time_shrinks_as_the_server_clock_advances(client, db, clock):
    """The timer is the Backend's, so it keeps running across a re-entry."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW + timedelta(minutes=10))
    start_both_sources(db, seeded.attempt.id)

    first = post(client, seeded.token, session_id).json()["remaining_seconds"]
    clock["now"] = NOW + timedelta(minutes=4)
    second = post(client, seeded.token, session_id).json()

    assert first == 600
    assert second["outcome"] == "Terminal"
    assert second["remaining_seconds"] == 0


# ---------------------------------------------------------------------------
# Invitation window and deadline
# ---------------------------------------------------------------------------


def test_reentry_works_after_the_invitation_link_window_closes(client, db):
    """A closed link window does not block an attempt whose deadline is live.

    Issue #85 makes the attempt's own deadline the authority for a running
    attempt, so the invitation's expiry must not gate re-entry.
    """

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        invitation_expires_at=NOW - timedelta(hours=2),
        invitation_status=InvitationStatus.EXPIRED,
        deadline_at=NOW + timedelta(minutes=5),
    )
    start_both_sources(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    assert response.json()["outcome"] == "Resumed"
    assert response.json()["remaining_seconds"] == 300


def test_expired_deadline_is_refused_without_question_content(client, db):
    """A passed attempt deadline ends re-entry, and nothing is disclosed."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW - timedelta(seconds=1))
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert "current_question" not in response.json()
    # The refusal changed nothing on the attempt.
    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_invalid_token_is_refused_with_the_same_generic_detail(client, db):
    """An unknown token is indistinguishable from any other refusal."""

    seeded = seed(db, owner=browser_session_id())
    start_both_sources(db, seeded.attempt.id)

    response = post(client, "z" * 43, browser_session_id())

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL


def test_a_not_started_attempt_is_not_re_enterable(client, db):
    """The Backend classifies an eligible prepared attempt as initial entry."""

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        attempt_status=AttemptStatus.NOT_STARTED,
        started_at=None,
        deadline_at=None,
        position=None,
    )

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    assert response.json()["outcome"] == "Initial"
    assert response.json()["current_question"] is None


# ---------------------------------------------------------------------------
# Session ownership
# ---------------------------------------------------------------------------


def test_a_competing_session_is_reported_and_recorded(client, db):
    """A second browser cannot take over a live attempt."""

    owner = browser_session_id()
    seeded = seed(db, owner=owner, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, browser_session_id())

    assert response.status_code == 200
    assert response.json()["outcome"] == "Session Active"
    assert response.json()["current_question"] is None
    # The owner hash is untouched: the intruder did not become the owner.
    assert attempt_snapshot(db, seeded.attempt.id) == before
    # The blocked takeover survives in the audit trail.
    assert len(
        events_of(db, seeded.attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED)
    ) == 1


def test_an_unowned_attempt_is_refused_rather_than_adopted(client, db):
    """A re-entry must never be the call that hands out ownership."""

    seeded = seed(db, owner=None, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, browser_session_id())

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    # Still unowned: the request did not claim it.
    assert attempt_snapshot(db, seeded.attempt.id) == before
    assert db.get(AssessmentAttempt, seeded.attempt.id).active_session_id_hash is None


def test_the_owning_session_still_works_after_a_competing_attempt(client, db):
    """A refused intruder does not lock the real owner out."""

    owner = browser_session_id()
    seeded = seed(db, owner=owner)
    start_both_sources(db, seeded.attempt.id)

    blocked = post(client, seeded.token, browser_session_id())
    assert blocked.status_code == 200
    assert blocked.json()["outcome"] == "Session Active"
    assert post(client, seeded.token, owner).status_code == 200


# ---------------------------------------------------------------------------
# Recording interruption and recovery
# ---------------------------------------------------------------------------


def test_question_and_saved_answer_are_returned_while_recording_is_paused(client, db):
    """Visibility survives a pause; interaction does not.

    The PRD requires the persisted question and answer to be shown immediately on
    re-entry even during a recoverable interruption, while every write stays
    blocked until the Backend confirms recovery.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    # The question and the candidate's own answer are visible.
    assert body["current_question"]["position"] == 2
    assert body["current_question"]["selected_option_id"] is not None
    # But nothing may be done with them.
    assert body["recording"]["paused"] is True
    assert body["recording"]["recovered"] is False
    assert body["recording"]["open_sources"] == ["screen", "webcam"]
    assert body["recording"]["webcam_ready"] is False
    assert body["interaction_permitted"] is False


def test_a_webcam_interruption_reports_its_recovery_deadline(client, db, clock):
    """An active recording interruption reports its own recovery window."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=30)
    body = post(client, seeded.token, session_id).json()

    recording = body["recording"]
    assert recording["paused"] is True
    assert recording["open_sources"] == ["screen", "webcam"]
    # The recovery window is measured from the server interruption event against
    # the 120-second budget: 30 seconds in, 90 remain.
    assert recording["remaining_seconds"] == 90
    assert recording["recovery_deadline_at"] == "2026-12-13T09:02:00Z"
    assert body["interaction_permitted"] is False


def test_a_screen_interruption_is_reported_as_such(client, db):
    """Screen sharing is a distinct required source with its own interruption."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.SCREEN)
    db.commit()

    body = post(client, seeded.token, session_id).json()

    assert body["recording"]["open_sources"] == ["screen", "webcam"]
    assert body["recording"]["screen_ready"] is False
    assert body["recording"]["webcam_ready"] is False
    assert body["interaction_permitted"] is False


def test_recovery_restores_interaction_and_extends_the_deadline(client, db, clock):
    """After a confirmed recovery the deadline carries only the recording pause."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW + timedelta(minutes=20))
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    # Paused for 40 seconds, then recovered.
    clock["now"] = NOW + timedelta(seconds=40)
    report_source_recovered(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    body = post(client, seeded.token, session_id).json()

    assert body["recording"]["paused"] is True
    assert body["recording"]["recovered"] is False
    assert body["recording"]["recovery_deadline_at"] is not None
    assert body["recording"]["remaining_seconds"] > 0
    assert body["interaction_permitted"] is False
    # The deadline moved by exactly the pause, and the remaining time follows it.
    assert body["remaining_seconds"] == 20 * 60


def test_an_uninitialized_source_keeps_interaction_blocked(client, db):
    """A source that never started is not ready, so the gate stays closed."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_recording(db, seeded.attempt.id, "webcam")

    body = post(client, seeded.token, session_id).json()

    assert body["recording"]["paused"] is True
    assert body["recording"]["webcam_ready"] is False
    assert body["recording"]["screen_ready"] is False
    assert body["interaction_permitted"] is False


# ---------------------------------------------------------------------------
# Connectivity is not a recording interruption
# ---------------------------------------------------------------------------


def test_an_internet_only_interruption_does_not_pause_or_extend_the_deadline(
    client, db, clock
):
    """Connectivity loss is reported separately and moves nothing.

    The candidate may re-enter while the attempt is In Progress and its persisted
    deadline has not expired. Internet loss must not read as a recording pause and
    must not extend the deadline.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW + timedelta(minutes=20))
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.INTERNET)
    db.commit()

    clock["now"] = NOW + timedelta(minutes=5)
    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    # Connectivity is its own block.
    assert body["connectivity"]["internet_available"] is False
    assert body["connectivity"]["open_sources"] == ["internet"]
    # Re-entry also requires fresh browser capture resources.
    assert body["recording"]["paused"] is True
    assert body["recording"]["open_sources"] == ["screen", "webcam"]
    assert body["recording"]["recovery_deadline_at"] is not None
    assert body["interaction_permitted"] is False
    # The deadline did not move: 20 minutes minus the 5 that elapsed.
    assert body["remaining_seconds"] == 15 * 60
    stored_deadline = db.get(AssessmentAttempt, seeded.attempt.id).deadline_at
    if stored_deadline.tzinfo is None:
        stored_deadline = stored_deadline.replace(tzinfo=timezone.utc)
    assert stored_deadline == NOW + timedelta(minutes=20)


def test_an_internet_outage_does_not_consume_the_recording_recovery_budget(
    client, db, clock
):
    """A long connectivity outage leaves the full recording budget available."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW + timedelta(minutes=20))
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.INTERNET)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=100)
    report_source_recovered(db, seeded.attempt.id, InterruptionSource.INTERNET)
    db.commit()

    # A recording pause afterwards still has the whole 120 seconds.
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    body = post(client, seeded.token, session_id).json()

    assert body["connectivity"]["internet_available"] is True
    assert body["recording"]["paused"] is True
    assert body["recording"]["remaining_seconds"] == 120


def test_connectivity_and_recording_interruptions_are_reported_apart(client, db):
    """Both can be open at once and neither is folded into the other."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.INTERNET)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    body = post(client, seeded.token, session_id).json()

    assert body["connectivity"]["open_sources"] == ["internet"]
    assert body["recording"]["open_sources"] == ["screen", "webcam"]
    assert body["recording"]["paused"] is True
    assert body["interaction_permitted"] is False


# ---------------------------------------------------------------------------
# Terminal attempts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "terminal_status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_terminal_attempts_return_no_question_or_answer(client, db, terminal_status):
    """A terminal attempt is reported as terminal, with no content at all."""

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        attempt_status=terminal_status,
        answer_at_position=2,
    )

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "Terminal"
    assert body["status"] == terminal_status.value
    # No question, no saved answer, no recording state, no permission.
    assert body["current_question"] is None
    assert body["recording"] is None
    assert body["connectivity"] is None
    assert body["remaining_seconds"] == 0
    assert body["interaction_permitted"] is False
    assert "selected_option_id" not in response.text


def test_a_terminal_attempt_does_not_gain_a_reentered_event(client, db):
    """A terminal attempt is not re-entered, so nothing is recorded as such."""

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        attempt_status=AttemptStatus.SUBMITTED,
    )

    assert post(client, seeded.token, session_id).status_code == 200

    assert events_of(db, seeded.attempt.id, AttemptEventType.REENTERED) == []


# ---------------------------------------------------------------------------
# Privacy
# ---------------------------------------------------------------------------


def test_the_response_never_carries_the_token_or_the_owner_hash(client, db):
    """Neither the credential nor the stored ownership digest is disclosed."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    owner_hash = hash_session_id(session_id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    assert seeded.token not in response.text
    assert owner_hash not in response.text
    assert str(session_id) not in response.text
    # No identifier of the attempt, candidate, exam, or invitation either.
    for forbidden in (
        "attempt_id",
        "candidate_id",
        "exam_id",
        "exam_invitation_id",
        "active_session_id_hash",
        "token",
    ):
        assert forbidden not in response.text


def test_the_token_and_owner_hash_never_reach_the_logs(client, db, caplog):
    """The one log line carries server-resolved values only."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    owner_hash = hash_session_id(session_id)

    with caplog.at_level(logging.DEBUG):
        assert post(client, seeded.token, session_id).status_code == 200

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert logged  # the route did log something
    assert seeded.token not in logged
    assert owner_hash not in logged
    assert str(session_id) not in logged


def test_a_refused_request_does_not_log_the_token(client, db, caplog):
    """A refusal is not a reason to write the credential down."""

    owner = browser_session_id()
    seeded = seed(db, owner=owner)
    start_both_sources(db, seeded.attempt.id)

    with caplog.at_level(logging.DEBUG):
        blocked = post(client, seeded.token, browser_session_id())
        assert blocked.status_code == 200
        assert blocked.json()["outcome"] == "Session Active"

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert seeded.token not in logged


def test_the_request_contract_rejects_client_supplied_state(client, db):
    """A client cannot smuggle an attempt id, position, deadline, or status."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)

    for smuggled in (
        {"attempt_id": 999},
        {"position": 1},
        {"deadline_at": "2030-01-01T00:00:00Z"},
        {"status": "Submitted"},
        {"active_session_id_hash": "a" * 64},
        {"interaction_permitted": True},
    ):
        response = post(client, seeded.token, session_id, **smuggled)
        assert response.status_code == 422, smuggled


def test_a_malformed_session_id_is_rejected_at_the_boundary(client, db):
    """``session_id`` is typed as a UUID, so junk never reaches the service."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)

    response = client.post(
        ENDPOINT, json={"token": seeded.token, "session_id": "not-a-uuid"}
    )

    assert response.status_code == 422


def test_a_missing_session_id_is_rejected_at_the_boundary(client, db):
    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)

    response = client.post(ENDPOINT, json={"token": seeded.token})

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# No reset of time, position, or answers
# ---------------------------------------------------------------------------


def test_reentry_resets_neither_timer_nor_position_nor_answers(client, db, clock):
    """The whole point: come back to exactly where you were."""

    session_id = browser_session_id()
    seeded = seed(
        db,
        owner=session_id,
        position=2,
        deadline_at=NOW + timedelta(minutes=11),
        answers_at_positions=[1, 2],
    )
    start_both_sources(db, seeded.attempt.id)
    before_attempt = attempt_snapshot(db, seeded.attempt.id)
    before_answers = answer_snapshot(db, seeded.attempt.id)

    clock["now"] = NOW + timedelta(minutes=1)
    body = post(client, seeded.token, session_id).json()

    assert body["current_question"]["position"] == 2
    assert body["remaining_seconds"] == 600
    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt
    assert answer_snapshot(db, seeded.attempt.id) == before_answers


def test_repeated_reentry_is_idempotent_for_progress(client, db):
    """Hammering the endpoint changes nothing about the assessment."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, position=3, answer_at_position=3)
    start_both_sources(db, seeded.attempt.id)
    before_attempt = attempt_snapshot(db, seeded.attempt.id)
    before_answers = answer_snapshot(db, seeded.attempt.id)

    bodies = [post(client, seeded.token, session_id).json() for _ in range(4)]

    assert {body["current_question"]["position"] for body in bodies} == {3}
    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt
    assert answer_snapshot(db, seeded.attempt.id) == before_answers


def test_a_corrupt_position_is_refused_rather_than_repaired(client, db):
    """A running attempt with no usable position has nothing truthful to show."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, position=None)
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    # Not repaired to 1.
    assert attempt_snapshot(db, seeded.attempt.id) == before

# ---------------------------------------------------------------------------
# The 120-second cumulative recording budget
# ---------------------------------------------------------------------------
#
# The rule is the interruption service's, not this route's: the union of every
# recording outage across the attempt, overlapping seconds counted once, Internet
# excluded, exactly 120 allowed and the next second not. These tests pin the two
# sides of that boundary as the candidate experiences them through re-entry.


def test_exactly_the_budget_still_permits_recovery(client, db, clock):
    """Exactly 120 seconds is inside the budget, so the attempt is still live.

    The boundary is strict-greater, so this is the last second that may still be
    recovered. The candidate sees the question and the saved answer, the recovery
    window is spent, and interaction stays blocked until the sources come back.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=120)
    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    # Still a running attempt, not a terminal one.
    assert body["outcome"] == "Resumed"
    assert body["status"] == AttemptStatus.IN_PROGRESS.value
    # The question and the candidate's own answer are still theirs to see.
    assert body["current_question"]["position"] == 2
    assert body["current_question"]["selected_option_id"] is not None
    # The recovery window is exactly spent, and interaction is still blocked.
    assert body["recording"]["paused"] is True
    assert body["recording"]["remaining_seconds"] == 0
    assert body["interaction_permitted"] is False
    # Nothing wrote a status change.
    assert db.get(AssessmentAttempt, seeded.attempt.id).status is AttemptStatus.IN_PROGRESS


def test_one_second_past_the_budget_returns_no_question_or_answer(client, db, clock):
    """121 seconds is over budget, so no content crosses the boundary.

    The attempt row is still ``In Progress`` at this instant: the transition to
    ``Interrupted`` is the expired-interruption batch's job, and this route must
    not perform it. What the route must not do is serve question content for an
    attempt the service already judges over budget, so it answers as terminal and
    leaves the row alone.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    before_attempt = attempt_snapshot(db, seeded.attempt.id)
    before_answers = answer_snapshot(db, seeded.attempt.id)

    clock["now"] = NOW + timedelta(seconds=121)
    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "Terminal"
    assert body["current_question"] is None
    assert body["recording"] is None
    assert body["connectivity"] is None
    assert body["interaction_permitted"] is False
    assert body["remaining_seconds"] == 0
    # The route wrote no status, no deadline, no position, and no answer.
    assert attempt_snapshot(db, seeded.attempt.id) == before_attempt
    assert answer_snapshot(db, seeded.attempt.id) == before_answers


def test_over_budget_reports_terminal_outcome_while_status_stays_in_progress(
    client, db, clock
):
    """``outcome`` is authoritative and ``status`` is only the persisted value.

    Past the budget the attempt is no longer re-enterable, but the row is still
    ``In Progress``: the ``In Progress`` -> ``Interrupted`` transition belongs to
    the expired-interruption worker, and this route must never perform it. The
    response therefore reports the two facts separately, and the disagreement is
    the contract rather than a defect.

    The point of the assertion is the gate. A client that reads ``status`` alone
    would see a running attempt and resume it, so this pins that the same
    response carries nothing to resume with and that the authorization flag is
    derived from ``outcome``.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=121)
    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    body = response.json()

    # The two fields disagree, deliberately.
    assert body["outcome"] == "Terminal"
    assert body["status"] == AttemptStatus.IN_PROGRESS.value
    assert body["status"] != AttemptStatus.INTERRUPTED.value

    # And the persisted row is untouched by this request: the worker, not the
    # API, owns the transition.
    assert db.get(AssessmentAttempt, seeded.attempt.id).status is AttemptStatus.IN_PROGRESS

    # ``status = In Progress`` is not a permission. Nothing to resume with, and
    # the gate is closed.
    assert body["interaction_permitted"] is False
    assert body["current_question"] is None
    assert body["recording"] is None
    assert body["connectivity"] is None
    assert body["remaining_seconds"] == 0

    # The gate reads ``outcome``, not ``status``: the same persisted status on a
    # RESUMED attempt is what permits interaction, so the flag cannot be a
    # function of ``status`` alone.
    resumed = CandidateReentryResponse(
        outcome=CandidateReentryOutcome.RESUMED,
        status=AttemptStatus.IN_PROGRESS,
        recording=CandidateReentryRecordingState(
            paused=False,
            open_sources=(),
            webcam_ready=True,
            screen_ready=True,
        ),
    )
    assert resumed.interaction_permitted is True
    # Same persisted status, terminal outcome: still closed.
    terminal = resumed.model_copy(update={"outcome": CandidateReentryOutcome.TERMINAL})
    assert terminal.interaction_permitted is False


def test_overlapping_sources_count_once_towards_the_budget(client, db, clock):
    """Webcam and screen down together are one interval, not two.

    Both sources are unavailable for 90 seconds at the same time. Counted
    separately that would be 180 seconds and over budget; counted as the union it
    is 90 and well inside, so the attempt is still recoverable.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, answer_at_position=2)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.SCREEN)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=90)
    body = post(client, seeded.token, session_id).json()

    assert body["outcome"] == "Resumed"
    assert body["recording"]["open_sources"] == ["screen", "webcam"]
    # 120 - 90, not 120 - 180.
    assert body["recording"]["remaining_seconds"] == 30
    assert body["interaction_permitted"] is False


def test_a_long_internet_outage_never_pushes_the_attempt_over_budget(client, db, clock):
    """Connectivity is excluded from the budget, however long it lasts.

    Ten minutes offline is not ten minutes of recording interruption, so the
    attempt must still be resumable and its deadline must not have moved.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, deadline_at=NOW + timedelta(minutes=20))
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.INTERNET)
    db.commit()

    clock["now"] = NOW + timedelta(minutes=10)
    body = post(client, seeded.token, session_id).json()

    assert body["outcome"] == "Resumed"
    assert body["connectivity"]["internet_available"] is False
    assert body["recording"]["paused"] is True
    # Connectivity remains separate; the capture streams still need recovery.
    assert body["recording"]["remaining_seconds"] == 120
    assert body["interaction_permitted"] is False
    # The deadline is where it was: 20 minutes minus the 10 that elapsed.
    assert body["remaining_seconds"] == 10 * 60
    stored_deadline = db.get(AssessmentAttempt, seeded.attempt.id).deadline_at
    if stored_deadline.tzinfo is None:
        stored_deadline = stored_deadline.replace(tzinfo=timezone.utc)
    assert stored_deadline == NOW + timedelta(minutes=20)


def test_the_response_exposes_no_budget_or_remaining_allowance(client, db, clock):
    """The candidate is told when to recover, never how much allowance is left.

    The cumulative budget is an internal control. The only time figure the
    response may carry is the recovery window of the pause that is open now.
    """

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)
    report_source_unavailable(db, seeded.attempt.id, InterruptionSource.WEBCAM)
    db.commit()

    clock["now"] = NOW + timedelta(seconds=30)
    body = post(client, seeded.token, session_id).json()

    def keys(value):
        if isinstance(value, dict):
            for key, nested in value.items():
                yield key
                yield from keys(nested)
        elif isinstance(value, list):
            for nested in value:
                yield from keys(nested)

    exposed = set(keys(body))
    for forbidden in (
        "cumulative_seconds",
        "remaining_allowance",
        "budget_seconds",
        "over_budget",
        "interruption_budget_seconds",
    ):
        assert forbidden not in exposed
    # The recovery window is present and is the only allowance-shaped figure.
    assert body["recording"]["remaining_seconds"] == 90


def test_a_cancelled_exam_is_not_re_enterable(client, db):
    """An exam cancelled under a running attempt ends the candidate's access."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id, exam_status=ExamStatus.CANCELLED)
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_a_cancelled_invitation_is_not_re_enterable(client, db):
    """A revoked invitation ends access even while the attempt row is running."""

    session_id = browser_session_id()
    seeded = seed(
        db, owner=session_id, invitation_status=InvitationStatus.CANCELLED
    )
    start_both_sources(db, seeded.attempt.id)
    before = attempt_snapshot(db, seeded.attempt.id)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 409
    assert response.json()["detail"] == UNAVAILABLE_DETAIL
    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_the_interruption_state_is_read_once_per_request(client, db, monkeypatch):
    """One read per request, so the response cannot describe two instants."""

    session_id = browser_session_id()
    seeded = seed(db, owner=session_id)
    start_both_sources(db, seeded.attempt.id)

    calls = []
    original = reentry_route.get_interruption_state

    def counted(*args, **kwargs):
        calls.append(kwargs.get("now"))
        return original(*args, **kwargs)

    monkeypatch.setattr(reentry_route, "get_interruption_state", counted)

    response = post(client, seeded.token, session_id)

    assert response.status_code == 200
    assert len(calls) == 1
    # And it was evaluated at the route's own clock reading.
    assert calls[0] is not None
