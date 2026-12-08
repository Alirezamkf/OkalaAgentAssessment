"""Issue #136 tests: assessment submission and scoring orchestration.

These are orchestration-level tests. Every case calls
``submit_and_score_assessment`` and asserts on the HTTP-free result and on the
database afterwards, so what is under test is the sequencing, the transaction
boundary between submission and scoring, the retry behaviour, and the privacy of
the result. Issue #133's submission rules and Issue #135's scoring rules are
covered exhaustively by their own suites and are not re-tested here.

What this suite is built to prove
---------------------------------
* A successful submission is followed by a successful scoring, and both score
  columns are persisted.
* A scoring failure leaves the attempt ``Submitted`` with its original completion
  instant and its score columns untouched. The submission is committed before
  scoring starts, so the scoring rollback cannot reach it.
* A retry after a scoring failure scores the attempt, and a retry after a full
  success reports the original submission instant with identical scores.
* A calculated zero is distinguishable from a ``NULL`` that was never calculated.
* A submission refusal propagates as Issue #133's own error and scoring is never
  invoked.
* The result exposes no attempt, candidate, exam, or invitation identifier, no
  question or option text, no correct-option identifier, and no per-question
  correctness.
* The route-level transaction behaviour: exactly two commits on success, a
  rollback on a scoring failure, and a rollback when the submission commit fails.

Isolation
---------
``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it, and no PostgreSQL server is contacted.

Restoring the variable is necessary but not sufficient, and the difference
matters. ``app.core.config`` reads ``DATABASE_URL`` once into a module-level
``settings`` singleton, and ``app.database.connection`` builds its global engine
from ``settings.database_url`` rather than from the environment. A module that
imported ``app.database.connection`` after this one would therefore build the
global engine from whatever ``settings`` still held, even with the environment
already restored. So both are put back together, immediately after the last
required import.

Two cases are handled, and both are covered by their own subprocess test. If
``app.core.config`` was already imported by an earlier module, its captured value
is restored and the environment's value is never substituted for it. If it was not
imported before this module, this module's own imports created the singleton, so it
is restored to the environment value that was in force before this module ran --
the empty string when nothing was set, which reproduces the original condition
instead of leaving a temporary URL that would be mistaken for configuration. This
module never imports ``app.database.connection``, so it neither builds nor touches
the global engine.

Every test runs on its own in-memory SQLite database created from the real ORM
metadata. That proves the sequencing, the persistence, the retry behaviour, and
the transaction boundary. It does **not** prove PostgreSQL row locking or real
concurrent serialization: ``FOR UPDATE`` is a no-op on SQLite, and a test that
claimed otherwise would be claiming something the dialect cannot support. The
concurrency tests here therefore prove the *repeated-call* behaviour, which is
what the existing infrastructure can honestly establish.

The clock is patched, not trusted. The submission service reads
``candidate_assessment_submission._utc_now`` and the invitation validation reads
``invitation_validation._utc_now``; both are pinned to ``NOW`` so the deadline
comparison and the stored ``completed_at`` are deterministic.
"""

import logging
import os
import sys

# Must precede every ``app.*`` import: ``app.core.config`` raises at import time
# when DATABASE_URL is unset, and it reads the variable once at import. The host
# is loopback and the port is the discard port, so a stray connection attempt is
# refused immediately instead of reaching anything real.
TEST_DATABASE_URL = (
    "postgresql+psycopg://issue136:issue136@127.0.0.1:1/issue136_test_unused"
)

# The value this module found, so it can be put back. Importing this module has to
# set DATABASE_URL, because ``app.core.config`` reads it once at import time and
# raises when it is unset. What must not happen is the module *leaving* its own
# value behind: ``os.environ`` is process-global, and pytest imports every test
# module during collection, so a leaked value would become the configuration of
# every module collected afterwards.
_ORIGINAL_DATABASE_URL = os.environ.get("DATABASE_URL")

# ``app.core.config`` may already have been imported by an earlier test module, in
# which case its ``settings`` singleton holds a value that was read from whatever
# the environment said at that moment. That value is not necessarily the one this
# module sees now, so it is captured separately rather than assumed to equal
# ``_ORIGINAL_DATABASE_URL``. ``_SETTINGS_WAS_LOADED`` records whether there was a
# singleton to restore at all.
_SETTINGS_MODULE_NAME = "app.core.config"
_SETTINGS_WAS_LOADED = _SETTINGS_MODULE_NAME in sys.modules
_ORIGINAL_SETTINGS_DATABASE_URL = (
    sys.modules[_SETTINGS_MODULE_NAME].settings.database_url
    if _SETTINGS_WAS_LOADED
    else None
)

os.environ["DATABASE_URL"] = TEST_DATABASE_URL

from datetime import datetime, timedelta, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.database.base import Base  # noqa: E402
from app.models import (  # noqa: E402
    AssessmentAttempt,
    AttemptEvent,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.services import assessment_submission_scoring_orchestration as orchestration  # noqa: E402
from app.services import candidate_assessment_submission as submission_service  # noqa: E402
from app.services import invitation_validation as validation_service  # noqa: E402
from app.services import official_score_calculation as scoring_service  # noqa: E402
from app.services.assessment_submission_scoring_orchestration import (  # noqa: E402
    AttemptResolutionError,
    ScoreCalculationFailedError,
    SubmissionScoringResult,
    submit_and_score_assessment,
)
from app.services.attempt_question_ordering import ensure_question_order  # noqa: E402
from app.services.candidate_assessment_submission import (  # noqa: E402
    SubmissionNotAllowedError,
)
from app.services.invitation_token import (  # noqa: E402
    generate_invitation_token,
    hash_invitation_token,
)
from app.services.official_score_calculation import (  # noqa: E402
    AttemptNotScorableError,
)

# The last ``app.*`` import is above, so the temporary value has done its job.
#
# Restoring the environment variable is not enough on its own. ``app.core.config``
# reads ``DATABASE_URL`` once, into a module-level ``settings`` singleton, and
# ``app.database.connection`` builds its global engine from
# ``settings.database_url`` -- not from the environment. So if this module is
# collected before anything imports ``app.database.connection``, a later module's
# import would build the global engine from the *temporary* URL that ``settings``
# is still holding, even though the environment has already been restored. The
# environment variable and the settings singleton therefore have to be put back
# together.
#
# Two cases, and both are restored:
#
# 1. ``app.core.config`` was already imported by an earlier module. The singleton
#    then holds a value that was read from whatever the environment said at that
#    moment, which is not necessarily what this module sees now. That captured
#    value is what goes back; the environment's value is not substituted for it,
#    because overwriting a value this module never set would corrupt it.
#
# 2. ``app.core.config`` was not imported before this module. This module's own
#    imports created the singleton, so it was built from the temporary URL and
#    would otherwise keep it. It is restored to the environment value that was in
#    force *before* this module ran -- which is what ``Settings`` would have read
#    had this module never touched anything. When nothing was set, that is the
#    empty string, the state in which ``Settings`` refuses to construct: the
#    original condition is reproduced rather than replaced by a temporary URL that
#    would be mistaken for real configuration.
#
# This module does not import ``app.database.connection``, so it never builds or
# touches the global engine itself. Every test runs on its own private in-memory
# SQLite engine and never uses the global one.
if _ORIGINAL_DATABASE_URL is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _ORIGINAL_DATABASE_URL

_settings_module = sys.modules.get(_SETTINGS_MODULE_NAME)
if _settings_module is not None:
    _settings_module.settings.database_url = (
        _ORIGINAL_SETTINGS_DATABASE_URL
        if _SETTINGS_WAS_LOADED
        else (_ORIGINAL_DATABASE_URL or "")
    )

NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
BASE = NOW - timedelta(minutes=10)
DAY = timedelta(days=1)

# The generic message a scoring failure carries. Pinned as a literal so a change
# to the wording is a deliberate edit to this suite rather than a silent drift.
SCORING_FAILED_DETAIL = (
    "The assessment was submitted but its official score could not be calculated"
)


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
    ``create_all`` and restored immediately: the JSONB server default on
    ``attempt_events.event_metadata`` and the partial unique index that enforces
    one correct option per question. Both are restored in ``finally`` so the
    metadata is left exactly as the models declare it.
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
def isolated_database():
    """A private in-memory SQLite database, and proof it is the only one in play.

    The global engine is deliberately not imported here. Importing
    ``app.database.connection`` would build an engine from ``settings.database_url``
    as a side effect, which is exactly the coupling this suite avoids: the tests
    need a private engine, not a second global one.
    """

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    assert engine.url.get_backend_name() == "sqlite"
    assert engine.url.database in (None, "", ":memory:")

    _create_schema(engine)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(isolated_database):
    with Session(isolated_database, expire_on_commit=False) as session:
        yield session


@pytest.fixture(autouse=True)
def pinned_clock(monkeypatch):
    """Pin both clocks the call path reads.

    The orchestration passes ``now_fn`` through to the submission service, but the
    attempt resolution calls the validation service without one, so its module
    clock must be pinned as well or the deadline comparison would depend on wall
    time.
    """

    monkeypatch.setattr(submission_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(validation_service, "_utc_now", lambda: NOW)


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------


class World:
    """Everything one seeded attempt needs, so a test can aim at any part."""

    def __init__(self, candidate, exam, invitation, attempt, questions, options, token):
        self.candidate = candidate
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions
        self.options = options
        self.token = token

    def option(self, question_index, option_index=1):
        return self.options[self.questions[question_index].id][option_index]


def seed_world(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    position=1,
    question_count=3,
    options_per_question=3,
    token=None,
    started_at=BASE,
    deadline_at=NOW + timedelta(minutes=20),
    expires_at=NOW + DAY,
    completed_at=None,
    create_attempt=True,
    exam_name="Issue 136 exam",
):
    """One candidate, exam, invitation, attempt, and its question snapshot.

    The order is built by the real Issue #123 service, so the snapshot the score
    is computed over is the one production writes. Option 1 of every question is
    the correct one, so a test can choose an exact score by answering a known
    number of questions correctly.
    """

    suffix = generate_invitation_token()[:12]
    raw_token = token if token is not None else generate_invitation_token()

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
        name=f"{exam_name} {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=NOW - DAY,
        available_until=NOW + DAY,
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    questions = []
    options = {}
    for index in range(question_count):
        question = ExamQuestion(
            exam_id=exam.id,
            text=f"Snapshot question {index + 1}",
            score=10 + index,
        )
        db.add(question)
        db.flush()
        questions.append(question)

        question_options = []
        for option_index in range(options_per_question):
            option = ExamQuestionOption(
                exam_question_id=question.id,
                text=f"Option {option_index + 1} of question {index + 1}",
                position=option_index + 1,
                is_correct=option_index == 0,
            )
            db.add(option)
            question_options.append(option)
        db.flush()
        options[question.id] = question_options

    candidate = Candidate(
        first_name="Sara",
        last_name="Ahmadi",
        email=f"{suffix}@example.com",
        phone="+989121234567",
    )
    db.add(candidate)
    db.flush()

    invitation = ExamInvitation(
        candidate_id=candidate.id,
        exam_id=exam.id,
        token_hash=hash_invitation_token(raw_token),
        status=InvitationStatus.ACCEPTED,
        created_at=NOW - 2 * DAY,
        expires_at=expires_at,
        identity_verified_at=NOW - DAY,
    )
    db.add(invitation)
    db.flush()

    attempt = None
    if create_attempt:
        attempt = AssessmentAttempt(
            exam_id=exam.id,
            candidate_id=candidate.id,
            exam_invitation_id=invitation.id,
            status=status,
            started_at=started_at,
            deadline_at=deadline_at,
            completed_at=completed_at,
            current_question_position=position,
        )
        db.add(attempt)
        db.flush()

    for question in questions:
        db.add(
            ExamInvitationQuestion(
                exam_invitation_id=invitation.id,
                exam_question_id=question.id,
                exam_id=exam.id,
            )
        )
    db.flush()

    if attempt is not None:
        ensure_question_order(db, attempt.id)
    db.commit()

    return World(candidate, exam, invitation, attempt, questions, options, raw_token)


def answer(db, world, question_index, *, option_index=1, cleared=False):
    """Store one answer row, either selected or explicitly cleared.

    ``option_index=0`` is the correct option in this fixture, so a test that wants
    a known score answers with ``option_index=0`` for the questions it wants to
    earn.
    """

    row = CandidateAnswer(
        attempt_id=world.attempt.id,
        exam_question_id=world.questions[question_index].id,
        selected_option_id=(
            None if cleared else world.option(question_index, option_index).id
        ),
        submitted_at=BASE,
    )
    db.add(row)
    db.commit()
    return row


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------


def stored_row(db, attempt_id):
    """The persisted attempt columns this suite cares about."""

    return db.execute(
        select(
            AssessmentAttempt.status,
            AssessmentAttempt.completed_at,
            AssessmentAttempt.official_score,
            AssessmentAttempt.max_score,
        ).where(AssessmentAttempt.id == attempt_id)
    ).one()


def stored_completed_at(db, attempt_id):
    """The stored completion instant, normalized to aware UTC.

    SQLite drops ``tzinfo`` on the way out, so a naive value read back here is
    attached to UTC. The services always write UTC, so this normalizes rather than
    guesses.
    """

    value = stored_row(db, attempt_id).completed_at
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


# ---------------------------------------------------------------------------
# 1. Successful submission followed by successful scoring
# ---------------------------------------------------------------------------


def test_a_successful_submission_is_followed_by_a_successful_scoring(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.status is AttemptStatus.SUBMITTED
    assert result.submitted_at == NOW
    assert result.official_score == Decimal("0.00")
    assert result.max_score == Decimal("33.00")


def test_the_attempt_is_submitted_and_scored_in_the_database(db):
    world = seed_world(db)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.SUBMITTED
    assert row.official_score == Decimal("0.00")
    assert row.max_score == Decimal("33.00")


def test_a_correct_answer_earns_its_question_weight(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # Question 1 carries weight 10, questions 2 and 3 carry 11 and 12.
    assert result.official_score == Decimal("10.00")
    assert result.max_score == Decimal("33.00")


def test_every_correct_answer_earns_the_full_maximum(db):
    world = seed_world(db)
    for index in range(3):
        answer(db, world, index, option_index=0)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.official_score == Decimal("33.00")
    assert result.official_score == result.max_score


def test_a_wrong_answer_earns_nothing(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=1)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.official_score == Decimal("0.00")


def test_the_unanswered_count_is_carried_through_from_the_submission(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=0)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.unanswered_question_count == 1


# ---------------------------------------------------------------------------
# 2. Persistence of both score fields
# ---------------------------------------------------------------------------


def test_both_score_columns_are_persisted_together(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=0)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score == Decimal("21.00")
    assert row.max_score == Decimal("33.00")


def test_the_score_columns_are_null_before_the_orchestration_runs(db):
    world = seed_world(db)

    row = stored_row(db, world.attempt.id)
    assert row.official_score is None
    assert row.max_score is None


def test_the_max_score_covers_the_whole_exam_not_only_the_assigned_subset(db):
    """FR-28: the maximum is the exam's total weight.

    The fixture assigns every question, so this pins the value the two sums must
    agree on when the assignment happens to be the whole exam. The distinction
    between the two sums belongs to Issue #135's suite, which covers a partial
    assignment.
    """

    world = seed_world(db, question_count=4)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.max_score == Decimal("46.00")


def test_the_persisted_values_survive_a_fresh_session(db, isolated_database):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    with Session(isolated_database, expire_on_commit=False) as fresh:
        row = stored_row(fresh, world.attempt.id)
        assert row.status is AttemptStatus.SUBMITTED
        assert row.official_score == Decimal("10.00")
        assert row.max_score == Decimal("33.00")


# ---------------------------------------------------------------------------
# 3. Scoring failure after successful submission
# ---------------------------------------------------------------------------


def test_a_scoring_failure_leaves_the_attempt_submitted(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.SUBMITTED


def test_a_scoring_failure_preserves_the_original_completion_instant(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert stored_completed_at(db, world.attempt.id) == NOW


def test_a_scoring_failure_leaves_the_score_columns_untouched(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score is None
    assert row.max_score is None


def test_a_scoring_database_failure_leaves_the_attempt_submitted(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError("persistence failure injected by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.SUBMITTED
    assert row.official_score is None


def test_the_submission_is_committed_before_scoring_starts(db, monkeypatch):
    """The boundary itself, observed from inside the scoring call.

    A second session reads the attempt while scoring is in progress. If the
    submission were still uncommitted, that session could not see ``Submitted``;
    because it can, the commit provably happened first.
    """

    world = seed_world(db)
    observed = {}

    def observe_then_score(session, attempt_id):
        with Session(session.get_bind(), expire_on_commit=False) as other:
            observed["status"] = stored_row(other, attempt_id).status
            observed["completed_at"] = stored_completed_at(other, attempt_id)
        return scoring_service.calculate_official_score(session, attempt_id)

    monkeypatch.setattr(orchestration, "calculate_official_score", observe_then_score)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert observed["status"] is AttemptStatus.SUBMITTED
    assert observed["completed_at"] == NOW


def test_a_scoring_failure_does_not_revert_the_status_to_in_progress(db, monkeypatch):
    """The outcome the issue forbids, asserted directly."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert stored_row(db, world.attempt.id).status is not AttemptStatus.IN_PROGRESS
    assert stored_row(db, world.attempt.id).status is AttemptStatus.SUBMITTED


def test_a_scoring_failure_message_carries_no_internals(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError(
            f"attempt {world.attempt.id} is In Progress and cannot be scored"
        )

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert str(caught.value) == SCORING_FAILED_DETAIL
    assert str(world.attempt.id) not in str(caught.value)
    assert "In Progress" not in str(caught.value)


def test_the_underlying_scoring_error_is_kept_as_the_cause(db, monkeypatch):
    """The cause is for the server log, not for a client, but it is not lost."""

    world = seed_world(db)
    original = AttemptNotScorableError("scoring refused by the test")

    def explode(*args, **kwargs):
        raise original

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert caught.value.__cause__ is original


# ---------------------------------------------------------------------------
# 4. Scoring retry after a previous failure
# ---------------------------------------------------------------------------


def test_a_retry_after_a_scoring_failure_scores_the_attempt(db, monkeypatch):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)
    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.official_score == Decimal("10.00")
    assert result.max_score == Decimal("33.00")


def test_a_retry_after_a_scoring_failure_keeps_the_original_submission_instant(
    db, monkeypatch
):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)
    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )

    later = NOW + timedelta(minutes=5)
    result = submit_and_score_assessment(db, world.token, now_fn=lambda: later)

    assert result.submitted_at == NOW
    assert stored_completed_at(db, world.attempt.id) == NOW


def test_a_retry_scores_the_same_answers_the_failed_attempt_left_behind(db, monkeypatch):
    """The retry reads persisted answers, so it cannot disagree with the first run."""

    world = seed_world(db)
    answer(db, world, 0, option_index=0)
    answer(db, world, 2, option_index=0)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)
    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # Question 1 weighs 10 and question 3 weighs 12.
    assert result.official_score == Decimal("22.00")


def test_a_retry_after_a_full_success_is_idempotent(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    first = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    second = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert second.official_score == first.official_score
    assert second.max_score == first.max_score
    assert second.submitted_at == first.submitted_at


def test_a_retry_does_not_need_a_persisted_scored_marker(db):
    """No marker exists, and none is needed: the calculation is idempotent."""

    world = seed_world(db)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    first_row = stored_row(db, world.attempt.id)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    second_row = stored_row(db, world.attempt.id)

    assert first_row.official_score == second_row.official_score
    assert first_row.max_score == second_row.max_score
    assert first_row.completed_at == second_row.completed_at


# ---------------------------------------------------------------------------
# 5. Repeated orchestration requests
# ---------------------------------------------------------------------------


def test_a_repeated_request_preserves_the_original_submission_timestamp(db):
    world = seed_world(db)
    first = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    later = NOW + timedelta(hours=2)
    second = submit_and_score_assessment(db, world.token, now_fn=lambda: later)

    assert first.submitted_at == NOW
    assert second.submitted_at == NOW
    assert stored_completed_at(db, world.attempt.id) == NOW


def test_a_repeated_request_keeps_the_scores_consistent(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)
    answer(db, world, 1, option_index=0)

    first = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    second = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    third = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert first.official_score == second.official_score == third.official_score
    assert first.max_score == second.max_score == third.max_score
    assert first.official_score == Decimal("21.00")


def test_many_repeated_requests_leave_one_consistent_row(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    for _ in range(5):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    rows = db.execute(
        select(AssessmentAttempt).where(AssessmentAttempt.id == world.attempt.id)
    ).all()
    assert len(rows) == 1
    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.SUBMITTED
    assert row.official_score == Decimal("10.00")
    assert row.max_score == Decimal("33.00")


def test_a_repeated_request_does_not_create_a_second_attempt(db):
    world = seed_world(db)
    before = db.execute(select(AssessmentAttempt.id)).all()

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    after = db.execute(select(AssessmentAttempt.id)).all()
    assert len(after) == len(before)


def test_a_repeated_request_does_not_rewrite_the_answers(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    before = db.execute(
        select(CandidateAnswer.id, CandidateAnswer.selected_option_id).order_by(
            CandidateAnswer.id
        )
    ).all()

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    after = db.execute(
        select(CandidateAnswer.id, CandidateAnswer.selected_option_id).order_by(
            CandidateAnswer.id
        )
    ).all()
    assert after == before


# ---------------------------------------------------------------------------
# 6. A valid zero is distinguishable from NULL
# ---------------------------------------------------------------------------


def test_a_valid_zero_is_persisted_as_zero_not_null(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert result.official_score == Decimal("0.00")
    row = stored_row(db, world.attempt.id)
    assert row.official_score is not None
    assert row.official_score == Decimal("0.00")


def test_an_unanswered_attempt_scores_zero_rather_than_staying_null(db):
    world = seed_world(db)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score is not None
    assert Decimal(row.official_score) == Decimal("0.00")


def test_a_cleared_answer_scores_zero_rather_than_staying_null(db):
    world = seed_world(db)
    answer(db, world, 0, cleared=True)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score is not None
    assert Decimal(row.official_score) == Decimal("0.00")


def test_a_zero_score_is_not_confused_with_a_missing_score(db, monkeypatch):
    """The two states are distinguishable in the database, not just in the result."""

    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)
    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    unscored = stored_row(db, world.attempt.id)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    scored = stored_row(db, world.attempt.id)

    assert unscored.official_score is None
    assert scored.official_score is not None
    assert scored.official_score == Decimal("0.00")
    assert unscored.official_score != scored.official_score


# ---------------------------------------------------------------------------
# 7. Submission refusal: scoring is not invoked
# ---------------------------------------------------------------------------


def test_a_not_started_attempt_is_refused_and_never_scored(db, monkeypatch):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)
    calls = []

    def record(*args, **kwargs):
        calls.append(args)
        raise AssertionError("scoring must not run for a refused submission")

    monkeypatch.setattr(orchestration, "calculate_official_score", record)

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert calls == []


def test_a_refused_submission_leaves_the_status_unchanged(db, monkeypatch):
    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.NOT_STARTED
    assert row.official_score is None


def test_a_cancelled_attempt_is_refused_and_never_scored(db, monkeypatch):
    world = seed_world(db, status=AttemptStatus.CANCELLED)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)


def test_an_unknown_token_is_refused_and_never_scored(db, monkeypatch):
    seed_world(db)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    # Issue #133 reports an unresolvable token as a generic submission refusal
    # rather than a distinct error, so the orchestration propagates that.
    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(
            db, "a-token-that-was-never-issued", now_fn=lambda: NOW
        )


def test_a_refused_submission_does_not_write_a_score(db, monkeypatch):
    world = seed_world(db, status=AttemptStatus.TIMED_OUT, completed_at=BASE)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score is None
    assert row.max_score is None
    assert row.status is AttemptStatus.TIMED_OUT


def test_an_expired_attempt_is_refused_and_never_scored(db, monkeypatch):
    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(submission_service.AttemptExpiredError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)


# ---------------------------------------------------------------------------
# 7b. A domain refusal rolls back the read transaction it left open
# ---------------------------------------------------------------------------
#
# These tests exercise the real Issue #133 service against a seeded state, not a
# stub that raises immediately. That distinction is the whole point: a stub that
# raises before touching the database never opens a transaction, so it cannot
# show whether the orchestration releases one. The real service reads before it
# refuses, which is what leaves the session holding an open read transaction.


def test_a_real_domain_refusal_leaves_no_open_transaction(db, monkeypatch):
    """A refused submission must not hand the caller a session mid-transaction."""

    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    assert not db.in_transaction()

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()


def test_a_real_expiry_refusal_leaves_no_open_transaction(db, monkeypatch):
    """The same, for the expiry branch of the service."""

    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(submission_service.AttemptExpiredError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()


def test_a_real_domain_refusal_propagates_the_exact_exception(db, monkeypatch):
    """The refusal reaches the caller as itself, unwrapped and not translated."""

    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # Not a scoring failure, and not a copy: the type is the service's own.
    assert type(caught.value) is SubmissionNotAllowedError
    assert not isinstance(caught.value, ScoreCalculationFailedError)
    assert caught.value.__cause__ is None


def test_a_real_domain_refusal_never_reaches_scoring(db, monkeypatch):
    """Scoring is not called, proven by a recorder rather than by a failure."""

    world = seed_world(db, status=AttemptStatus.CANCELLED)
    scored = []

    def recording_score(session, attempt_id):
        scored.append(attempt_id)
        raise AssertionError("scoring must not run")

    monkeypatch.setattr(orchestration, "calculate_official_score", recording_score)

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert scored == []


def test_the_session_is_usable_after_a_real_domain_refusal(db, monkeypatch):
    """A real query must work after the refusal, on the same session."""

    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # Not just in_transaction(): a real read against the real rows.
    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.NOT_STARTED
    assert row.completed_at is None
    assert row.official_score is None
    assert row.max_score is None


def test_a_real_domain_refusal_writes_nothing(db, monkeypatch):
    """The rollback must not be hiding a partial write."""

    world = seed_world(db, deadline_at=NOW - timedelta(minutes=1))

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(submission_service.AttemptExpiredError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.IN_PROGRESS
    assert row.completed_at is None
    assert row.official_score is None
    assert row.max_score is None


def test_a_domain_refusal_does_not_commit(db, monkeypatch):
    """The refusal path must not commit the read it performed."""

    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)
    events = []
    original_commit = Session.commit
    original_rollback = Session.rollback

    def counting_commit(self):
        events.append("commit")
        return original_commit(self)

    def counting_rollback(self):
        events.append("rollback")
        return original_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert events == ["rollback"]


def test_a_domain_refusal_after_database_access_rolls_back(db, monkeypatch):
    """A stub that queries first, then refuses, still gets a rollback.

    This is the case the review asked for when a focused monkeypatch is used
    instead of the real service: the stub has to touch the database, otherwise it
    proves nothing about transaction release.
    """

    world = seed_world(db)
    events = []
    original_rollback = Session.rollback

    def counting_rollback(self):
        events.append("rollback")
        return original_rollback(self)

    def refusing_after_a_read(session, token, *, now_fn=None):
        # A real query, so the session is genuinely inside a transaction.
        session.execute(select(AssessmentAttempt.id).limit(1)).all()
        assert session.in_transaction()
        raise SubmissionNotAllowedError("refused after a read")

    monkeypatch.setattr(Session, "rollback", counting_rollback)
    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", refusing_after_a_read
    )
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run"),
    )

    with pytest.raises(SubmissionNotAllowedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert events == ["rollback"]
    assert not db.in_transaction()


# ---------------------------------------------------------------------------
# 8. No candidate-facing leakage
# ---------------------------------------------------------------------------


def test_the_result_exposes_exactly_the_allowed_fields(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert set(result.__dataclass_fields__) == {
        "status",
        "submitted_at",
        "unanswered_question_count",
        "official_score",
        "max_score",
    }


def test_the_result_carries_no_identifier(db):
    """Every field is compared by value, not by substring.

    A substring check over ``repr`` would be meaningless here: the identifiers are
    small integers and the timestamp is full of digits, so ``"1" in repr`` is true
    for reasons that have nothing to do with leakage. The fields are therefore
    checked for identity with the seeded rows, which is the property that matters.
    """

    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    values = {
        result.status,
        result.submitted_at,
        result.unanswered_question_count,
        result.official_score,
        result.max_score,
    }

    for identifier in (
        world.attempt.id,
        world.candidate.id,
        world.exam.id,
        world.invitation.id,
    ):
        assert identifier not in values
        assert Decimal(identifier) not in values
        assert str(identifier) not in values


def test_the_result_carries_no_attempt_id_attribute(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not hasattr(result, "attempt_id")
    assert not hasattr(result, "candidate_id")
    assert not hasattr(result, "exam_id")
    assert not hasattr(result, "invitation_id")


def test_the_result_carries_no_question_or_option_text(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    rendered = repr(result)

    assert "Snapshot question" not in rendered
    assert "Option " not in rendered


def test_the_result_carries_no_correct_option_identifier(db):
    """No field is an option identifier, proved structurally rather than numerically.

    A numeric comparison cannot prove this: the only integer field is a count, and
    a count of three collides with an option id of three while meaning something
    entirely different. What actually matters is that no field *is* an option
    identifier, so the fields are checked by name and the one integer field is
    shown to be a count by deriving its value independently.
    """

    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    for field_name in result.__dataclass_fields__:
        assert "option" not in field_name
        assert "correct" not in field_name
        assert "question_id" not in field_name

    # The only integer field is the unanswered count, and its value is the number
    # of assigned questions minus the number answered -- a count, not an id.
    integer_fields = {
        name: value
        for name, value in vars(result).items()
        if isinstance(value, int) and not isinstance(value, bool)
    }
    assert integer_fields == {"unanswered_question_count": 2}


def test_the_result_carries_no_per_question_correctness(db):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not hasattr(result, "correct_question_count")
    assert not hasattr(result, "assigned_question_count")
    assert not hasattr(result, "answers")


def test_the_result_carries_no_answer_key_or_scoring_internals(db):
    world = seed_world(db)

    result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    for forbidden in (
        "is_correct",
        "correct_option",
        "answer_key",
        "selected_option",
        "question_order",
    ):
        assert not hasattr(result, forbidden)


def test_the_raw_token_is_never_logged(db, caplog):
    world = seed_world(db)

    with caplog.at_level(logging.DEBUG):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert world.token not in caplog.text
    assert hash_invitation_token(world.token) not in caplog.text


def test_the_raw_token_is_never_logged_on_a_scoring_failure(db, caplog, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ScoreCalculationFailedError):
            submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert world.token not in caplog.text


def test_the_raw_token_is_absent_from_the_error_message(db, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(ScoreCalculationFailedError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert world.token not in str(caught.value)
    assert world.token not in repr(caught.value)


def test_the_service_does_not_expose_an_attempt_id_in_its_public_result():
    """The dataclass is the whole internal surface of this module."""

    assert set(SubmissionScoringResult.__dataclass_fields__) == {
        "status",
        "submitted_at",
        "unanswered_question_count",
        "official_score",
        "max_score",
    }


# ---------------------------------------------------------------------------
# 8b. Logging privacy: no score value, on any path
# ---------------------------------------------------------------------------


def test_a_successful_scoring_does_not_log_the_score_values(db, caplog):
    """The success log states the status and nothing about the outcome."""

    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    with caplog.at_level(logging.DEBUG):
        result = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # The values are real and non-trivial, so their absence from the log means
    # something: 10.00 and 33.00 are both distinctive numbers.
    assert result.official_score == Decimal("10.00")
    assert result.max_score == Decimal("33.00")

    assert "10.00" not in caplog.text
    assert "33.00" not in caplog.text
    assert "official=" not in caplog.text
    assert "max=" not in caplog.text


def test_a_zero_score_is_not_logged_either(db, caplog):
    """A zero is still a score value, and it is still not logged."""

    world = seed_world(db)

    with caplog.at_level(logging.DEBUG):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert "official_score" not in caplog.text
    assert "max_score" not in caplog.text


def test_a_scoring_failure_does_not_log_the_score_values(db, caplog, monkeypatch):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    def explode(*args, **kwargs):
        raise AttemptNotScorableError("scoring refused by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ScoreCalculationFailedError):
            submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert "10.00" not in caplog.text
    assert "33.00" not in caplog.text
    assert "official=" not in caplog.text
    assert "max=" not in caplog.text


def test_a_persistence_failure_does_not_log_the_score_values(db, caplog, monkeypatch):
    world = seed_world(db)

    def explode(*args, **kwargs):
        raise SQLAlchemyError("persistence failure injected by the test")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ScoreCalculationFailedError):
            submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert "official=" not in caplog.text
    assert "max=" not in caplog.text


def test_no_log_line_carries_an_identifier_or_answer_data(db, caplog):
    """This module's own log records, checked against every forbidden shape.

    Scoped to this module's logger on purpose. Issue #133's submission service logs
    its own attempt id, and that is its decision to make, not this module's to
    change: this issue's scope is the orchestration. What is asserted here is that
    the orchestration adds nothing of that kind to the record.
    """

    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    with caplog.at_level(logging.DEBUG):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    text = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == orchestration.__name__
    )

    assert text != ""
    assert world.token not in text
    assert hash_invitation_token(world.token) not in text
    assert "Snapshot question" not in text
    assert "Option " not in text
    assert "attempt_id" not in text
    assert "selected_option" not in text
    assert "is_correct" not in text
    assert "official=" not in text
    assert "max=" not in text


def test_the_orchestration_source_logs_no_score_field():
    """A structural check, so a future edit cannot reintroduce the values."""

    source = open(orchestration.__file__, encoding="utf-8").read()

    assert "official=%s" not in source
    assert "max=%s" not in source
    assert "unanswered=%s" not in source


# ---------------------------------------------------------------------------
# 8c. The internal result is not a candidate-facing response
# ---------------------------------------------------------------------------


def test_the_result_is_not_reachable_from_any_candidate_route():
    """No API module imports this orchestration or its result.

    Issue #136 adds no endpoint and modifies none, so the internal result cannot
    reach a candidate by construction. This asserts the construction.
    """

    import pathlib

    api_root = pathlib.Path(orchestration.__file__).resolve().parents[1] / "api"
    offenders = []
    for path in api_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if "assessment_submission_scoring_orchestration" in text:
            offenders.append(str(path))

    assert offenders == []


def test_the_candidate_submission_response_still_carries_no_score():
    """Issue #132's contract is untouched: no score, no maximum, no identifiers."""

    from app.schemas.candidate_assessment_submission import (
        CandidateAssessmentSubmissionResponse,
    )

    fields = set(CandidateAssessmentSubmissionResponse.model_fields)

    assert fields == {"status", "submitted_at", "unanswered_question_count"}
    for forbidden in (
        "official_score",
        "max_score",
        "attempt_id",
        "candidate_id",
        "correct_answers",
    ):
        assert forbidden not in fields


def test_the_orchestration_result_is_a_different_type_from_the_candidate_response():
    """They are deliberately distinct, so one cannot be passed off as the other."""

    from app.schemas.candidate_assessment_submission import (
        CandidateAssessmentSubmissionResponse,
    )

    assert SubmissionScoringResult is not CandidateAssessmentSubmissionResponse
    assert not issubclass(
        SubmissionScoringResult, CandidateAssessmentSubmissionResponse
    )


# ---------------------------------------------------------------------------
# 9. Transaction rollback and commit behaviour
# ---------------------------------------------------------------------------


def test_a_successful_orchestration_commits_twice(db, monkeypatch):
    """One commit for the submission, one for the score, and no more."""

    world = seed_world(db)
    commits = []
    original_commit = Session.commit

    def counting_commit(self):
        commits.append(self)
        return original_commit(self)

    monkeypatch.setattr(Session, "commit", counting_commit)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert len(commits) == 2


def test_a_scoring_failure_rolls_back_after_the_submission_commit(db, monkeypatch):
    world = seed_world(db)
    events = []
    original_commit = Session.commit
    original_rollback = Session.rollback

    def counting_commit(self):
        events.append("commit")
        return original_commit(self)

    def counting_rollback(self):
        events.append("rollback")
        return original_rollback(self)

    monkeypatch.setattr(Session, "commit", counting_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptNotScorableError("scoring refused by the test")
        ),
    )

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert events == ["commit", "rollback"]


def test_a_failed_submission_commit_rolls_back_and_never_scores(db, monkeypatch):
    world = seed_world(db)
    events = []
    original_commit = Session.commit
    original_rollback = Session.rollback

    def failing_commit(self):
        events.append("commit")
        raise SQLAlchemyError("commit failure injected by the test")

    def counting_rollback(self):
        events.append("rollback")
        return original_rollback(self)

    monkeypatch.setattr(Session, "commit", failing_commit)
    monkeypatch.setattr(Session, "rollback", counting_rollback)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run when the commit failed"),
    )

    with pytest.raises(SQLAlchemyError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert events == ["commit", "rollback"]


def test_a_failed_submission_commit_leaves_the_attempt_in_progress(db, monkeypatch):
    world = seed_world(db)
    original_commit = Session.commit

    def failing_commit(self):
        raise SQLAlchemyError("commit failure injected by the test")

    monkeypatch.setattr(Session, "commit", failing_commit)

    with pytest.raises(SQLAlchemyError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    monkeypatch.setattr(Session, "commit", original_commit)

    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.IN_PROGRESS
    assert row.completed_at is None
    assert row.official_score is None


def test_a_sqlalchemy_failure_inside_the_submission_service_rolls_back_and_never_scores(
    db, monkeypatch
):
    """A persistence failure from the service itself, not from ``commit``.

    This is the case the first boundary exists for. The submission service flushes
    inside its own body, so a ``SQLAlchemyError`` can surface there rather than at
    the commit. It must be handled identically: roll back, re-raise unchanged, and
    never start scoring. A boundary that only wrapped the commit would let this
    escape with a dirty session and no rollback.
    """

    world = seed_world(db)
    events = []
    original_rollback = Session.rollback

    def counting_rollback(self):
        events.append("rollback")
        return original_rollback(self)

    def failing_submission(session, token, *, now_fn=None):
        events.append("submission")
        raise SQLAlchemyError("persistence failure injected in the service")

    monkeypatch.setattr(Session, "rollback", counting_rollback)
    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", failing_submission
    )
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run when submission failed"),
    )

    with pytest.raises(SQLAlchemyError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert events == ["submission", "rollback"]


def test_a_sqlalchemy_failure_inside_the_submission_service_is_not_a_scoring_error(
    db, monkeypatch
):
    """It propagates as itself, not as ``ScoreCalculationFailedError``."""

    world = seed_world(db)
    original = SQLAlchemyError("persistence failure injected in the service")

    def failing_submission(session, token, *, now_fn=None):
        raise original

    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", failing_submission
    )

    with pytest.raises(SQLAlchemyError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert caught.value is original
    assert not isinstance(caught.value, ScoreCalculationFailedError)


def test_a_sqlalchemy_failure_inside_the_submission_service_leaves_a_usable_session(
    db, monkeypatch
):
    """The caller must be able to keep using the session afterwards."""

    world = seed_world(db)

    def failing_submission(session, token, *, now_fn=None):
        raise SQLAlchemyError("persistence failure injected in the service")

    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", failing_submission
    )

    with pytest.raises(SQLAlchemyError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()

    # A real query against the real row, which is the only proof that matters.
    row = stored_row(db, world.attempt.id)
    assert row.status is AttemptStatus.IN_PROGRESS
    assert row.completed_at is None
    assert row.official_score is None


def test_a_sqlalchemy_failure_inside_the_submission_service_never_scores(
    db, monkeypatch
):
    world = seed_world(db)
    scored = []

    def failing_submission(session, token, *, now_fn=None):
        raise SQLAlchemyError("persistence failure injected in the service")

    def recording_score(session, attempt_id):
        scored.append(attempt_id)
        raise AssertionError("scoring must not run")

    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", failing_submission
    )
    monkeypatch.setattr(orchestration, "calculate_official_score", recording_score)

    with pytest.raises(SQLAlchemyError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert scored == []


def test_a_submission_domain_refusal_still_propagates_unchanged(db, monkeypatch):
    """The domain-error behaviour is preserved by the widened boundary."""

    world = seed_world(db, status=AttemptStatus.NOT_STARTED, position=None)
    original = SubmissionNotAllowedError("refused by the test")

    def refusing_submission(session, token, *, now_fn=None):
        raise original

    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", refusing_submission
    )

    with pytest.raises(SubmissionNotAllowedError) as caught:
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert caught.value is original


def test_the_session_is_usable_after_a_scoring_failure(db, monkeypatch):
    """A rolled-back session must still be able to run a query."""

    world = seed_world(db)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptNotScorableError("scoring refused by the test")
        ),
    )

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert stored_row(db, world.attempt.id).status is AttemptStatus.SUBMITTED


def test_the_orchestration_leaves_no_open_transaction(db):
    world = seed_world(db)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()


def test_the_orchestration_leaves_no_open_transaction_after_a_failure(db, monkeypatch):
    world = seed_world(db)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptNotScorableError("scoring refused by the test")
        ),
    )

    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()


def test_an_unexpected_error_is_not_relabelled_as_a_scoring_failure(db, monkeypatch):
    """A programming error must surface as itself, not as a scoring problem."""

    world = seed_world(db)

    class Boom(RuntimeError):
        pass

    def explode(*args, **kwargs):
        raise Boom("unexpected programming error")

    monkeypatch.setattr(orchestration, "calculate_official_score", explode)

    with pytest.raises(Boom):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    # The submission is still durable even though the error was not a scoring one.
    assert stored_row(db, world.attempt.id).status is AttemptStatus.SUBMITTED


def test_an_unexpected_error_still_rolls_back(db, monkeypatch):
    world = seed_world(db)

    class Boom(RuntimeError):
        pass

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: (_ for _ in ()).throw(Boom("unexpected programming error")),
    )

    with pytest.raises(Boom):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert not db.in_transaction()


# ---------------------------------------------------------------------------
# 10. Repeated and concurrent calls
# ---------------------------------------------------------------------------


def test_two_sequential_calls_from_separate_sessions_agree(db, isolated_database):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    first = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    with Session(isolated_database, expire_on_commit=False) as second_session:
        second = submit_and_score_assessment(
            second_session, world.token, now_fn=lambda: NOW
        )

    assert second.submitted_at == first.submitted_at
    assert second.official_score == first.official_score
    assert second.max_score == first.max_score


def test_a_second_session_sees_the_committed_submission(db, isolated_database):
    """Proof the submission commit is visible outside the orchestrating session."""

    world = seed_world(db)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    with Session(isolated_database, expire_on_commit=False) as other:
        row = stored_row(other, world.attempt.id)
        assert row.status is AttemptStatus.SUBMITTED
        assert row.official_score == Decimal("0.00")


def test_a_concurrent_second_call_cannot_double_submit(db, isolated_database, monkeypatch):
    """The loser of a submission race takes the idempotent path.

    Real parallelism is not available on SQLite (``FOR UPDATE`` is a no-op), so
    this simulates the interleaving that matters: the second call starts after the
    first has already committed ``Submitted``. Issue #133's lock is what makes the
    real race safe; this pins the behaviour the orchestration depends on.
    """

    world = seed_world(db)
    first = submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    with Session(isolated_database, expire_on_commit=False) as second_session:
        second = submit_and_score_assessment(
            second_session, world.token, now_fn=lambda: NOW + timedelta(seconds=30)
        )

    assert second.status is AttemptStatus.SUBMITTED
    assert second.submitted_at == first.submitted_at
    assert stored_completed_at(db, world.attempt.id) == NOW


def test_a_repeated_call_after_a_scoring_failure_does_not_double_count(db, monkeypatch):
    world = seed_world(db)
    answer(db, world, 0, option_index=0)

    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptNotScorableError("scoring refused by the test")
        ),
    )
    with pytest.raises(ScoreCalculationFailedError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        scoring_service.calculate_official_score,
    )

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)
    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    row = stored_row(db, world.attempt.id)
    assert row.official_score == Decimal("10.00")
    assert row.max_score == Decimal("33.00")


# ---------------------------------------------------------------------------
# Attempt resolution
# ---------------------------------------------------------------------------


def test_an_attempt_that_cannot_be_resolved_raises_and_keeps_the_submission(db, monkeypatch):
    """A resolution failure is its own error, and the submission stays durable."""

    world = seed_world(db)

    monkeypatch.setattr(
        orchestration,
        "_resolve_submitted_attempt",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptResolutionError("resolution failed by the test")
        ),
    )

    with pytest.raises(AttemptResolutionError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert stored_row(db, world.attempt.id).status is AttemptStatus.SUBMITTED
    assert stored_row(db, world.attempt.id).official_score is None


def test_resolution_uses_the_token_and_not_a_caller_supplied_identifier(db):
    """The public signature accepts a token and no attempt identifier."""

    import inspect

    signature = inspect.signature(submit_and_score_assessment)
    parameters = list(signature.parameters)

    assert parameters[:2] == ["db", "token"]
    assert "attempt_id" not in parameters
    assert "candidate_id" not in parameters
    assert "invitation_id" not in parameters


def test_resolution_rejects_a_terminal_attempt_that_is_not_submitted(db, monkeypatch):
    """A Timed Out attempt is terminal but is not the attempt this call submitted."""

    world = seed_world(db, status=AttemptStatus.TIMED_OUT, completed_at=BASE)

    def fake_submission(session, token, *, now_fn=None):
        return submission_service.CandidateAssessmentSubmissionResponse(
            status=AttemptStatus.SUBMITTED,
            submitted_at=NOW,
            unanswered_question_count=0,
        )

    monkeypatch.setattr(orchestration, "submit_candidate_assessment", fake_submission)

    with pytest.raises(AttemptResolutionError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)


def test_a_resolution_failure_does_not_run_the_calculation(db, monkeypatch):
    world = seed_world(db)

    monkeypatch.setattr(
        orchestration,
        "_resolve_submitted_attempt",
        lambda *a, **k: (_ for _ in ()).throw(
            AttemptResolutionError("resolution failed by the test")
        ),
    )
    monkeypatch.setattr(
        orchestration,
        "calculate_official_score",
        lambda *a, **k: pytest.fail("scoring must not run without a resolved attempt"),
    )

    with pytest.raises(AttemptResolutionError):
        submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)


# ---------------------------------------------------------------------------
# Delegation: no business rule is duplicated here
# ---------------------------------------------------------------------------


def test_the_orchestration_delegates_the_submission_to_issue_133(db, monkeypatch):
    world = seed_world(db)
    calls = []
    original = submission_service.submit_candidate_assessment

    def recording_submission(session, token, *, now_fn=None):
        calls.append(token)
        return original(session, token, now_fn=now_fn)

    monkeypatch.setattr(
        orchestration, "submit_candidate_assessment", recording_submission
    )

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert calls == [world.token]


def test_the_orchestration_delegates_the_score_to_issue_135(db, monkeypatch):
    world = seed_world(db)
    calls = []
    original = scoring_service.calculate_official_score

    def recording_score(session, attempt_id):
        calls.append(attempt_id)
        return original(session, attempt_id)

    monkeypatch.setattr(orchestration, "calculate_official_score", recording_score)

    submit_and_score_assessment(db, world.token, now_fn=lambda: NOW)

    assert calls == [world.attempt.id]


def test_the_orchestration_does_not_compute_a_score_itself():
    """No arithmetic on weights exists in this module."""

    source = open(orchestration.__file__, encoding="utf-8").read()

    assert "ExamQuestion" not in source
    assert "CandidateAnswer" not in source
    assert "AttemptQuestionOrder" not in source
    assert "is_correct" not in source


def test_the_orchestration_does_not_transition_a_status_itself():
    """The status is never assigned here; Issue #133 owns the transition."""

    source = open(orchestration.__file__, encoding="utf-8").read()

    assert "attempt.status =" not in source
    assert "status=AttemptStatus.SUBMITTED" not in source


# ---------------------------------------------------------------------------
# Test isolation: DATABASE_URL and the settings singleton
# ---------------------------------------------------------------------------


def test_the_environment_variable_is_restored_after_import():
    """Importing this module must not leave its own temporary URL behind.

    The assertion is about this module's temporary URL rather than about the live
    value matching what this module found. ``os.environ`` is process-global and
    shared with every other test module, and at least one neighbouring suite
    assigns ``DATABASE_URL`` without restoring it. Asserting that the live value
    still equals this module's saved copy would therefore be asserting a property
    of the whole suite, which this module cannot control.

    What this module is responsible for is that ``issue136_test_unused`` is not
    left behind, and that is what is checked.
    """

    import os as _os

    assert _os.environ.get("DATABASE_URL") != TEST_DATABASE_URL


def test_the_settings_singleton_does_not_hold_the_temporary_url():
    """The part that the environment variable alone does not cover.

    ``app.database.connection`` builds its global engine from
    ``settings.database_url``, so a temporary value left in the singleton would
    configure the global engine of any module imported later -- even with the
    environment already restored.

    This holds in both cases. When ``app.core.config`` was already imported, the
    captured prior value goes back. When it was not, this module's own imports
    created the singleton, so it is restored to the environment value that was in
    force before this module ran. Either way the temporary URL must not survive.
    """

    from app.core.config import settings

    assert settings.database_url != TEST_DATABASE_URL


def test_the_settings_singleton_was_restored_to_the_prior_state():
    """Each case is restored to what was actually there, not to a guess."""

    from app.core.config import settings

    if _SETTINGS_WAS_LOADED:
        # A value this module never set: it goes back untouched.
        assert settings.database_url == _ORIGINAL_SETTINGS_DATABASE_URL
    else:
        # No prior singleton: it is restored to the pre-test environment value,
        # which is the empty string when nothing was set.
        assert settings.database_url == (_ORIGINAL_DATABASE_URL or "")


def test_a_pre_existing_singleton_value_survives_this_modules_import():
    """Case 1: ``app.core.config`` was already imported before this module.

    In-process this cannot be demonstrated when this module is collected first,
    because then there is no prior value to preserve. A subprocess can set up the
    exact situation, and it must be set up so the two candidate values *differ*:
    the singleton is configured while the environment holds one URL, then the
    environment is changed to another before this module is imported. A restore
    that reuses the environment value therefore produces a different, wrong answer,
    which is what makes this test able to fail.

    Without the fix the singleton ends up holding the environment's URL instead of
    the value it actually had before this module ran.
    """

    import subprocess
    import textwrap

    script = textwrap.dedent(
        """
        import os
        import sys

        EARLY = "postgresql+psycopg://early:early@127.0.0.1:1/early_db"
        LATER = "postgresql+psycopg://later:later@127.0.0.1:1/later_db"

        # The singleton is configured while the environment holds EARLY, exactly as
        # an earlier test module would have left it.
        os.environ["DATABASE_URL"] = EARLY

        sys.path.insert(0, ".")
        sys.path.insert(0, "tests")

        from app.core.config import settings

        assert settings.database_url == EARLY, settings.database_url

        # The environment then moves on, as another module assigning DATABASE_URL
        # would move it. The singleton still holds EARLY.
        os.environ["DATABASE_URL"] = LATER

        # Now collect this module. It sets its own temporary URL and must put back
        # what it found: EARLY in the singleton, LATER in the environment.
        import tests.test_assessment_submission_scoring_orchestration  # noqa: F401

        print("SINGLETON=" + settings.database_url)
        print("ENVIRON=" + str(os.environ.get("DATABASE_URL")))
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_repo_backend_root()),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, completed.stderr

    lines = _subprocess_output(completed.stdout)

    # The singleton keeps the value it actually had, not the environment's.
    assert lines["SINGLETON"] == (
        "postgresql+psycopg://early:early@127.0.0.1:1/early_db"
    )
    # The environment keeps the value it actually had.
    assert lines["ENVIRON"] == "postgresql+psycopg://later:later@127.0.0.1:1/later_db"


def test_a_singleton_created_by_this_module_does_not_keep_the_temporary_url():
    """Case 2: ``app.core.config`` was not imported before this module.

    This is the case the earlier form missed. Nothing imported the configuration
    first, so this module's own imports create the singleton -- and it is built
    from the temporary URL. Leaving it there would hand a later module an engine
    pointing at the discard port.

    The subprocess sets a real environment value before importing this module, and
    the singleton must come back holding that value rather than the temporary URL.
    """

    import subprocess
    import textwrap

    script = textwrap.dedent(
        """
        import os
        import sys

        PRIOR = "postgresql+psycopg://prior:prior@127.0.0.1:1/prior_db"
        os.environ["DATABASE_URL"] = PRIOR

        sys.path.insert(0, ".")
        sys.path.insert(0, "tests")

        # Nothing has imported app.core.config yet.
        assert "app.core.config" not in sys.modules

        import tests.test_assessment_submission_scoring_orchestration as module

        # The module created the singleton itself, so there was no prior value.
        assert module._SETTINGS_WAS_LOADED is False

        from app.core.config import settings

        print("SINGLETON=" + settings.database_url)
        print("ENVIRON=" + str(os.environ.get("DATABASE_URL")))
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_repo_backend_root()),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, completed.stderr

    lines = _subprocess_output(completed.stdout)

    # The singleton holds the pre-test environment value, not the temporary URL.
    assert lines["SINGLETON"] == (
        "postgresql+psycopg://prior:prior@127.0.0.1:1/prior_db"
    )
    assert lines["ENVIRON"] == "postgresql+psycopg://prior:prior@127.0.0.1:1/prior_db"
    assert lines["SINGLETON"] != TEST_DATABASE_URL


def test_a_singleton_created_by_this_module_is_empty_when_nothing_was_set():
    """Case 2 with no prior environment value: the original condition is restored.

    ``Settings`` refuses to construct without ``DATABASE_URL``, so the state to
    reproduce is "unset", which the singleton represents as the empty string. The
    temporary URL must not be left behind to stand in for real configuration.
    """

    import subprocess
    import textwrap

    script = textwrap.dedent(
        """
        import os
        import sys

        os.environ.pop("DATABASE_URL", None)

        sys.path.insert(0, ".")
        sys.path.insert(0, "tests")

        assert "app.core.config" not in sys.modules

        import tests.test_assessment_submission_scoring_orchestration as module

        assert module._SETTINGS_WAS_LOADED is False
        assert module._ORIGINAL_DATABASE_URL is None

        from app.core.config import settings

        print("SINGLETON=" + repr(settings.database_url))
        print("ENVIRON=" + repr(os.environ.get("DATABASE_URL")))
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_repo_backend_root()),
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 0, completed.stderr

    lines = _subprocess_output(completed.stdout)

    # Empty string in the singleton, and the variable genuinely unset.
    assert lines["SINGLETON"] == "''"
    assert lines["ENVIRON"] == "None"
    assert TEST_DATABASE_URL not in completed.stdout


def _subprocess_output(stdout):
    """The ``KEY=value`` lines a probe script printed."""

    return dict(
        line.split("=", 1)
        for line in stdout.splitlines()
        if "=" in line and line.split("=", 1)[0] in {"SINGLETON", "ENVIRON"}
    )


def _repo_backend_root():
    """The backend directory, which is the working directory the suite runs from."""

    import pathlib

    return pathlib.Path(__file__).resolve().parents[1]


def test_this_module_never_imports_the_global_database_connection():
    """It must not build or touch the global engine.

    Every test here runs on a private in-memory engine, so the global one is
    irrelevant to this suite. Not importing it is what keeps this module from
    instantiating an engine at all. Checked against the module's import statements
    rather than its prose, so the docstring that explains this cannot satisfy it.
    """

    import ast

    tree = ast.parse(open(__file__, encoding="utf-8").read())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    assert "app.database.connection" not in imported
    assert not any(
        name.startswith("app.database.connection") for name in imported
    )


def test_the_suite_does_not_use_the_global_engine(isolated_database):
    """The private engine is a different object from the global one, when present."""

    connection = sys.modules.get("app.database.connection")
    if connection is not None:
        assert isolated_database is not connection.engine
