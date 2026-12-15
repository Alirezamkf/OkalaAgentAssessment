"""Issue #141 focused tests: the expired recording interruption processor.

These run on in-memory SQLite and prove the batch processor's logic: discovery of
attempts whose cumulative recording pause is over budget, starvation-safe ordering
of that bounded discovery, finalization of an offline candidate's attempt, the
server-recorded terminal timestamp, the exact ``> 120`` boundary, one attempt-wide
budget shared by webcam and screen, Internet exclusion, overlap and touching
counted once, answer preservation, scoring only after the durable transition,
scoring-failure containment, idempotency of repeated and concurrent runs,
per-attempt failure isolation, and the timeout-service coordination.

The offline case, precisely
---------------------------
The synchronous service (Issue #140 / #313) re-evaluates the budget on every
report, so a candidate who is *present* is finalized by their own request. The gap
this processor fills is the candidate who is **not**: a source goes down, the
report opens the outage, and then no further request ever arrives while the clock
runs past the budget. ``go_offline`` below reproduces exactly that -- it opens the
outage through the authoritative service and commits it, then advances the clock
with nobody reporting. The attempt is left ``In Progress`` and over budget, which
is the state the batch must find.

No scheduler is tested here, because this issue owns none: the processor is a
callable bounded batch and Issue #139 owns polling, lifecycle, and configuration.
The tests call ``process_expired_recording_interruptions`` directly, which is the
same entry point a scheduler would use.

They do not prove PostgreSQL ``FOR UPDATE`` serialization or native-enum
behaviour. ``FOR UPDATE`` is a no-op on SQLite, so concurrency is exercised as
repeated sequential execution, which is what the dialect can actually demonstrate.
A PostgreSQL suite would be needed for true serialization, and it is out of scope
for this issue.

``DATABASE_URL`` is assigned before any ``app.*`` import because
``app.core.config`` reads it once at import time and raises when it is unset. The
value is deliberately unreachable: loopback host, discard port. Nothing here
connects to it. Isolation comes from the private in-memory SQLite engine below,
which is built from the real ORM metadata.
"""

import copy
import os

# Must precede every ``app.*`` import.
os.environ["DATABASE_URL"] = (
    "postgresql+psycopg://issue141:issue141@127.0.0.1:1/issue141_test_unused"
)

from datetime import datetime, timedelta, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

import pytest  # noqa: E402
from sqlalchemy import (  # noqa: E402
    Column,
    MetaData,
    PrimaryKeyConstraint,
    Table,
    create_engine,
    event,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.dialects.sqlite import INTEGER  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402
from sqlalchemy.sql.sqltypes import BigInteger  # noqa: E402

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus  # noqa: E402
from app.models.attempt_event import AttemptEvent, AttemptEventType  # noqa: E402
from app.models.attempt_question_order import AttemptQuestionOrder  # noqa: E402
from app.models.candidate_answer import CandidateAnswer  # noqa: E402
from app.models.exam import Exam, ExamStatus  # noqa: E402
from app.models.exam_question import ExamQuestion  # noqa: E402
from app.models.exam_question_option import ExamQuestionOption  # noqa: E402
from app.models.recording_metadata import RecordingMetadata, RecordingStatus  # noqa: E402
from app.services import expired_recording_interruption as service  # noqa: E402
from app.services import recording_interruption as interruption  # noqa: E402
from app.services.expired_recording_interruption import (  # noqa: E402
    AttemptNotExpirableError,
    ExpiredInterruptionOutcome,
    find_expired_attempt_ids,
    process_expired_recording_interruption,
    process_expired_recording_interruptions,
)
from app.services.official_score_calculation import (  # noqa: E402
    OfficialScoreCalculationError,
)
from app.services.recording_interruption import (  # noqa: E402
    INTERRUPTION_BUDGET_SECONDS,
    InterruptionSource,
    report_source_recovered,
    report_source_unavailable,
)

BASE = datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# SQLite harness
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_as_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(BigInteger, "sqlite")
def _bigint_as_sqlite(type_, compiler, **kwargs):
    return compiler.visit_INTEGER(INTEGER(), **kwargs)


def _table_from(model, *, drop_foreign_keys):
    """Build a SQLite table from the ORM's own columns.

    ``id`` is declared ``Integer`` because SQLite only autoincrements an
    ``INTEGER PRIMARY KEY``; the ORM's ``BigInteger`` would leave the column
    without a generated value on this dialect. Constraints are carried over as
    independent copies unless ``drop_foreign_keys`` is set, which is needed for
    the parent tables this suite does not create.

    The copies matter. Handing a production ``Constraint`` object to a new
    ``Table`` makes SQLAlchemy re-parent it: ``constraint.table`` is rebound to
    the throwaway table while the object stays in the production table's
    constraint set. Anything that later reaches a constraint through
    ``constraint.table`` -- as ``test_exam_publication`` does when it relaxes a
    CHECK -- then edits the wrong table and the production constraint survives.
    ``copy.copy`` gives each temporary table its own constraint objects, so the
    production metadata is never touched. ``Constraint.copy()`` would do the
    same but is deprecated since 1.4.
    """

    columns = [
        Column(
            column.name,
            INTEGER() if column.primary_key else column.type,
            primary_key=column.primary_key,
            nullable=column.nullable,
            default=column.default,
            server_default=column.server_default,
        )
        for column in model.__table__.columns
    ]
    constraints = [
        copy.copy(constraint)
        for constraint in list(model.__table__.constraints)
        if not isinstance(constraint, PrimaryKeyConstraint)
        and not (
            drop_foreign_keys
            and constraint.__class__.__name__ == "ForeignKeyConstraint"
        )
    ]
    return Table(model.__tablename__, MetaData(), *columns, *constraints)


@pytest.fixture
def engine():
    """In-memory SQLite with foreign keys enforced."""

    eng = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(eng, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    # ``attempt_events.event_metadata`` declares a PostgreSQL server default of
    # ``'{}'::jsonb``, which SQLite cannot parse. It is neutralised for the
    # duration of the create and restored in ``finally``, so the metadata is left
    # exactly as the model declares it.
    metadata_column = AttemptEvent.__table__.c.event_metadata
    original_default = metadata_column.server_default
    metadata_column.server_default = None
    try:
        with eng.begin() as connection:
            _table_from(Exam, drop_foreign_keys=True).create(connection)
            _table_from(AssessmentAttempt, drop_foreign_keys=True).create(connection)
            _table_from(CandidateAnswer, drop_foreign_keys=True).create(connection)
            _table_from(ExamQuestion, drop_foreign_keys=True).create(connection)
            _table_from(ExamQuestionOption, drop_foreign_keys=True).create(connection)
            _table_from(AttemptQuestionOrder, drop_foreign_keys=True).create(connection)
            _table_from(RecordingMetadata, drop_foreign_keys=False).create(connection)
            _table_from(AttemptEvent, drop_foreign_keys=False).create(connection)
    finally:
        metadata_column.server_default = original_default

    yield eng
    eng.dispose()


@pytest.fixture
def db(engine):
    """A session that keeps loaded values readable after flush."""

    with Session(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
def clock(monkeypatch):
    """A controllable server clock.

    The interruption service reads time only through its own ``_utc_now``, so
    patching that one function moves the whole budget calculation. Tests advance it
    explicitly instead of sleeping, which keeps the suite fast and the durations
    exact.
    """

    class Clock:
        def __init__(self):
            self.now = BASE

        def __call__(self):
            return self.now

        def advance(self, seconds):
            self.now = self.now + timedelta(seconds=seconds)

    fake = Clock()
    monkeypatch.setattr(interruption, "_utc_now", fake)
    return fake


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------

_exam_counter = {"n": 0}
_invitation_counter = {"n": 0}


def seed_exam(db, *, duration_minutes=25):
    """The exam an attempt belongs to.

    ``Exam.name`` carries a unique constraint, so the name is made unique per
    seed. A batch test seeds several attempts and would otherwise collide.
    """

    _exam_counter["n"] += 1
    exam = Exam(
        name=f"exam-{_exam_counter['n']}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=duration_minutes,
        available_from=BASE - timedelta(hours=1),
        available_until=BASE + timedelta(hours=6),
        created_by_hr_user_id=1,
    )
    db.add(exam)
    db.flush()
    return exam


def seed_attempt(
    db,
    *,
    status=AttemptStatus.IN_PROGRESS,
    exam=None,
    with_webcam=True,
    with_screen=True,
    webcam_status=RecordingStatus.RECORDING,
    screen_status=RecordingStatus.RECORDING,
    position=1,
):
    """One attempt with its recording rows, ready to accrue interruptions.

    ``exam_invitation_id`` is unique per attempt, so it is made unique per seed. A
    batch test seeds several attempts and would otherwise collide.
    """

    if exam is None:
        exam = seed_exam(db)

    _invitation_counter["n"] += 1
    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=1,
        exam_invitation_id=_invitation_counter["n"],
        status=status,
        started_at=BASE,
        deadline_at=BASE + timedelta(minutes=exam.duration_minutes),
        current_question_position=position,
    )
    db.add(attempt)
    db.flush()

    if with_webcam:
        db.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source="webcam",
                status=webcam_status,
                started_at=BASE,
            )
        )
    if with_screen:
        db.add(
            RecordingMetadata(
                attempt_id=attempt.id,
                source="screen",
                status=screen_status,
                started_at=BASE,
            )
        )
    db.flush()

    # The seeded attempt is committed, because that is the state the service is
    # handed in production: the row already exists and is durable, written by an
    # earlier request. The service rolls back the transaction it opens on its
    # no-op paths, so an uncommitted seed would be discarded by that rollback and
    # the test would be measuring the harness rather than the service.
    db.commit()
    return attempt


def seed_scorable_question(db, attempt, *, score=2):
    """Give the attempt one assigned question with one correct option.

    Scoring reads ``AttemptQuestionOrder`` for the assigned set, so a scorable
    attempt needs that row. The question and its options exist so the score has a
    real maximum to divide by. ``ExamQuestionOption.position`` is required by the
    model, so it is set here rather than left to a default.
    """

    question = ExamQuestion(
        exam_invitation_id=attempt.exam_invitation_id,
        text="q1",
        score=score,
    )
    db.add(question)
    db.flush()

    correct = ExamQuestionOption(
        exam_invitation_id=attempt.exam_invitation_id,
        exam_question_id=question.id,
        text="correct",
        is_correct=True,
        position=1,
    )
    wrong = ExamQuestionOption(
        exam_invitation_id=attempt.exam_invitation_id,
        exam_question_id=question.id,
        text="wrong",
        is_correct=False,
        position=2,
    )
    db.add_all([correct, wrong])
    db.flush()

    db.add(
        AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=attempt.exam_invitation_id,
            exam_question_id=question.id,
            position=1,
        )
    )
    db.flush()
    db.commit()
    return question, correct, wrong


def add_answer(db, attempt, question, option):
    """Persist one candidate answer and return it."""

    answer = CandidateAnswer(
        attempt_id=attempt.id,
        exam_question_id=question.id,
        selected_option_id=option.id,
        submitted_at=BASE,
    )
    db.add(answer)
    db.flush()
    db.commit()
    return answer


def insert_event(db, attempt_id, event_type, *, source, occurred_at=None):
    """Write one attempt event directly, for states the service refuses to create.

    The synchronous service refuses to report an outage on an attempt that is not
    ``In Progress``, so a terminal attempt's event log has to be seeded directly.
    """

    db.add(
        AttemptEvent(
            attempt_id=attempt_id,
            event_type=event_type,
            occurred_at=occurred_at or BASE,
            event_metadata={"source": source.value},
        )
    )
    db.commit()


def go_offline(db, attempt_id, source, *, seconds, clock):
    """Open a recording outage, commit it, then let time pass with nobody reporting.

    This is the case the processor exists for. The report opens the outage through
    the authoritative service and the write is made durable, exactly as a real
    request would. The clock then advances with no further request, so the budget
    crosses while the candidate is absent and the attempt is left ``In Progress``
    and over budget.
    """

    report_source_unavailable(db, attempt_id, source)
    db.commit()
    clock.advance(seconds)


def recover(db, attempt_id, source, *, clock=None, seconds=0):
    """Close an outage through the authoritative service and commit it."""

    if clock is not None and seconds:
        clock.advance(seconds)
    report_source_recovered(db, attempt_id, source)
    db.commit()


def stored_status(db, attempt_id):
    """The persisted attempt status, read fresh from the database."""

    return db.execute(
        select(AssessmentAttempt.status).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one()


def stored_completed_at(db, attempt_id):
    """The persisted terminal instant, read fresh from the database.

    SQLite drops ``tzinfo`` on the way out, so a naive value read back is attached
    to UTC. The service always writes UTC, so this is a dialect artefact rather
    than a different instant.
    """

    value = db.execute(
        select(AssessmentAttempt.completed_at).where(AssessmentAttempt.id == attempt_id)
    ).scalar_one()
    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        return value.replace(tzinfo=timezone.utc)
    return value


def stored_scores(db, attempt_id):
    """The persisted score columns, read fresh from the database."""

    return db.execute(
        select(
            AssessmentAttempt.official_score,
            AssessmentAttempt.max_score,
        ).where(AssessmentAttempt.id == attempt_id)
    ).one()


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_an_offline_candidate_over_budget_is_discovered(db, clock):
    """The core case: nobody reported, and the attempt is still over budget."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS
    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == (attempt.id,)


def test_an_attempt_exactly_at_the_budget_is_not_discovered(db, clock):
    """Exactly 120 seconds is within budget, so the sweep must not touch it."""

    attempt = seed_attempt(db)
    go_offline(
        db,
        attempt.id,
        InterruptionSource.WEBCAM,
        seconds=INTERRUPTION_BUDGET_SECONDS,
        clock=clock,
    )

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == ()
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_an_attempt_one_second_past_the_budget_is_discovered(db, clock):
    """Strictly greater than 120 is over budget."""

    attempt = seed_attempt(db)
    go_offline(
        db,
        attempt.id,
        InterruptionSource.WEBCAM,
        seconds=INTERRUPTION_BUDGET_SECONDS + 1,
        clock=clock,
    )

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == (attempt.id,)


def test_an_internet_only_outage_is_never_discovered(db, clock):
    """Connectivity is excluded from the recording budget entirely."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.INTERNET, seconds=5000, clock=clock)

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == ()


def test_a_recovered_attempt_inside_the_budget_is_not_discovered(db, clock):
    """A candidate who recovered before the sweep arrived is left running."""

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    recover(db, attempt.id, InterruptionSource.WEBCAM, clock=clock, seconds=60)

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == ()


def test_an_already_interrupted_attempt_is_not_discovered(db, clock):
    """Discovery is bounded to In Progress, so a terminal attempt is not re-ended."""

    attempt = seed_attempt(db, status=AttemptStatus.INTERRUPTED)
    insert_event(
        db, attempt.id, AttemptEventType.CAMERA_STOPPED, source=InterruptionSource.WEBCAM
    )
    clock.advance(200)

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == ()


def test_discovery_respects_the_batch_size(db, clock):
    """The batch bound is honoured even when more attempts are expired."""

    attempts = []
    for _ in range(5):
        attempt = seed_attempt(db)
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
        db.commit()
        attempts.append(attempt)
    clock.advance(200)

    found = find_expired_attempt_ids(db, now=clock(), batch_size=2)

    assert len(found) == 2
    assert found == tuple(a.id for a in attempts[:2])


# ---------------------------------------------------------------------------
# Bounded discovery cannot be starved
# ---------------------------------------------------------------------------


def test_an_older_expired_attempt_is_not_starved_by_newer_open_interruptions(
    db, clock
):
    """The starvation case: newer, still-recoverable pauses must not fill the scan.

    Every attempt here is ``In Progress`` with an open recording interruption, so
    all of them are candidates. Only the oldest is over budget. Ordering the
    bounded scan by attempt id would measure the newer ones first, find them inside
    the budget, and never reach the expired attempt -- on this poll or any later
    one, because a newer attempt that is still recoverable keeps its place.

    Ordering by the oldest open interruption puts the expired attempt first, so it
    is discovered even when the scan window is one attempt wide.
    """

    expired = seed_attempt(db)
    report_source_unavailable(db, expired.id, InterruptionSource.WEBCAM)
    db.commit()

    # Five newer attempts whose interruptions opened later and are still inside
    # the budget. They are all higher ids than the expired attempt.
    for _ in range(5):
        clock.advance(10)
        newer = seed_attempt(db)
        report_source_unavailable(db, newer.id, InterruptionSource.WEBCAM)
        db.commit()

    # The oldest pause is now 50 + 121 = 171 seconds; each newer one is younger.
    clock.advance(121)

    found = find_expired_attempt_ids(db, now=clock(), batch_size=10, scan_limit=1)

    assert found == (expired.id,)


def test_discovery_measures_the_oldest_open_interruption_first(db, clock):
    """The scan order is the age of the open pause, not the attempt id."""

    first = seed_attempt(db)
    report_source_unavailable(db, first.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(30)

    second = seed_attempt(db)
    report_source_unavailable(db, second.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(100)

    # Both are over budget: 130 and 100... the second is not. Advance so both are.
    clock.advance(30)

    found = find_expired_attempt_ids(db, now=clock(), batch_size=10)

    # Both are expired and the result is ascending by id, but the scan reached the
    # older pause first, which is what a narrow window depends on.
    assert found == (first.id, second.id)
    assert find_expired_attempt_ids(db, now=clock(), batch_size=1, scan_limit=1) == (
        first.id,
    )


def test_a_recovered_attempt_does_not_hold_the_scan_window(db, clock):
    """A candidate who recovered sorts behind the ones still paused.

    A recovered attempt's union is fixed, so it cannot grow while it waits and it
    cannot be starved by anything newer. Ordering it last means the scan window is
    spent on pauses that are still accumulating.
    """

    recovered = seed_attempt(db)
    report_source_unavailable(db, recovered.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(60)
    report_source_recovered(db, recovered.id, InterruptionSource.WEBCAM)
    db.commit()

    expired = seed_attempt(db)
    report_source_unavailable(db, expired.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(121)

    # The recovered attempt is inside the budget at 60 seconds and the open one is
    # at 121, so exactly one is expired. With a one-attempt window the open pause
    # has to be the one measured.
    found = find_expired_attempt_ids(db, now=clock(), batch_size=1, scan_limit=1)

    assert found == (expired.id,)


def test_a_screen_only_interruption_is_ordered_by_its_own_start(db, clock):
    """Pairing is per source, so a screen pause is aged by the screen's start.

    A webcam outage that recovered must not make the attempt look older than the
    screen pause that is actually still open.
    """

    attempt = seed_attempt(db)
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(10)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    db.commit()

    other = seed_attempt(db)
    clock.advance(5)
    report_source_unavailable(db, other.id, InterruptionSource.WEBCAM)
    db.commit()

    # ``attempt``'s open screen pause started 5 seconds before ``other``'s webcam
    # pause, even though its webcam outage started earlier still.
    found = find_expired_attempt_ids(db, now=clock(), batch_size=10)
    assert found == ()

    clock.advance(120)

    # Screen pause is 125 seconds, webcam pause is 120: only the screen one expired.
    assert find_expired_attempt_ids(db, now=clock(), batch_size=10) == (attempt.id,)


def test_discovery_is_deterministic_for_attempts_sharing_a_start(db, clock):
    """Identical open starts fall back to the attempt id, so polls are stable."""

    attempts = []
    for _ in range(3):
        attempt = seed_attempt(db)
        report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
        db.commit()
        attempts.append(attempt)

    clock.advance(121)

    first = find_expired_attempt_ids(db, now=clock(), batch_size=10)
    second = find_expired_attempt_ids(db, now=clock(), batch_size=10)

    assert first == second == tuple(a.id for a in attempts)


def test_an_internet_only_attempt_never_occupies_the_scan_window(db, clock):
    """Connectivity telemetry is not a candidate, so it cannot crowd out a pause."""

    internet_only = seed_attempt(db)
    report_source_unavailable(db, internet_only.id, InterruptionSource.INTERNET)
    db.commit()

    expired = seed_attempt(db)
    report_source_unavailable(db, expired.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(121)

    assert find_expired_attempt_ids(db, now=clock(), batch_size=10, scan_limit=1) == (
        expired.id,
    )


# ---------------------------------------------------------------------------
# Cumulative budget: one attempt-wide allowance, shared by both sources
# ---------------------------------------------------------------------------


def test_webcam_and_screen_share_one_attempt_wide_budget(db, clock):
    """The budget is not per source: both draw from the same 120."""

    attempt = seed_attempt(db)

    # Webcam down 70 seconds, then screen joins. At the moment screen opens the
    # cumulative union is 70, still inside budget, so the synchronous service
    # leaves the attempt running. Both are then left open while time passes.
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=70, clock=clock)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    db.commit()
    clock.advance(70)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    # 0-140 webcam, 70-140 screen: the union is 140, not 210.
    assert result.cumulative_seconds == 140
    assert result.transitioned is True
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


def test_a_recovered_interruption_does_not_get_a_fresh_budget(db, clock):
    """Completed interruptions keep counting toward the same attempt-wide total."""

    attempt = seed_attempt(db)

    # 100 seconds already spent, recovered, and inside budget.
    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    recover(db, attempt.id, InterruptionSource.WEBCAM, clock=clock, seconds=100)
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS

    # A second, different source then runs 21 seconds with nobody reporting.
    go_offline(db, attempt.id, InterruptionSource.SCREEN, seconds=21, clock=clock)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    # 100 already spent + 21 more = 121. A per-incident budget would have allowed
    # the second incident its own 120 seconds and left this In Progress.
    assert result.cumulative_seconds == 121
    assert result.transitioned is True
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


def test_overlapping_intervals_are_counted_once(db, clock):
    """Two sources down together charge their shared seconds once."""

    attempt = seed_attempt(db)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=30, clock=clock)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    db.commit()
    clock.advance(70)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    # 0-100 webcam, 30-100 screen: the union is 100, not 170.
    assert result.cumulative_seconds == 100
    assert result.transitioned is False
    assert result.outcome is ExpiredInterruptionOutcome.NOT_EXPIRED
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_touching_intervals_are_counted_once(db, clock):
    """A webcam-to-screen hand-off with no gap is one continuous pause."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    # Recovered at exactly the instant the screen drops: the spans touch.
    clock.advance(60)
    report_source_recovered(db, attempt.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, attempt.id, InterruptionSource.SCREEN)
    db.commit()
    clock.advance(61)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.cumulative_seconds == 121
    assert result.transitioned is True


def test_internet_time_is_excluded_from_the_cumulative_total(db, clock):
    """A long connectivity outage adds nothing to the recording union."""

    attempt = seed_attempt(db)

    report_source_unavailable(db, attempt.id, InterruptionSource.WEBCAM)
    db.commit()
    recover(db, attempt.id, InterruptionSource.WEBCAM, clock=clock, seconds=30)

    report_source_unavailable(db, attempt.id, InterruptionSource.INTERNET)
    db.commit()
    recover(db, attempt.id, InterruptionSource.INTERNET, clock=clock, seconds=5000)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.cumulative_seconds == 30
    assert result.transitioned is False
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


# ---------------------------------------------------------------------------
# Boundary
# ---------------------------------------------------------------------------


def test_exactly_the_budget_is_not_interrupted(db, clock):
    """120 seconds exactly is within budget."""

    attempt = seed_attempt(db)
    go_offline(
        db,
        attempt.id,
        InterruptionSource.WEBCAM,
        seconds=INTERRUPTION_BUDGET_SECONDS,
        clock=clock,
    )

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.cumulative_seconds == 120
    assert result.transitioned is False
    assert result.outcome is ExpiredInterruptionOutcome.NOT_EXPIRED
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS


def test_one_second_past_the_budget_is_interrupted(db, clock):
    """121 seconds is strictly greater, so the attempt ends."""

    attempt = seed_attempt(db)
    go_offline(
        db,
        attempt.id,
        InterruptionSource.WEBCAM,
        seconds=INTERRUPTION_BUDGET_SECONDS + 1,
        clock=clock,
    )

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.cumulative_seconds == 121
    assert result.transitioned is True
    assert result.outcome is ExpiredInterruptionOutcome.INTERRUPTED
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


# ---------------------------------------------------------------------------
# Answers are preserved
# ---------------------------------------------------------------------------


def test_a_saved_answer_survives_the_offline_finalization(db, clock):
    """NFR-04 / FR-23: the ending never touches a saved answer."""

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    answer = add_answer(db, attempt, question, correct)

    before = (answer.id, answer.selected_option_id, answer.exam_question_id)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    db.refresh(answer)
    after = (answer.id, answer.selected_option_id, answer.exam_question_id)

    assert after == before
    rows = db.execute(
        select(CandidateAnswer).where(CandidateAnswer.attempt_id == attempt.id)
    ).scalars().all()
    assert len(rows) == 1


def test_no_answer_row_is_created_or_deleted(db, clock):
    """The processor never writes the answers table."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert db.execute(select(CandidateAnswer)).scalars().all() == []


# ---------------------------------------------------------------------------
# Scoring follows the durable transition
# ---------------------------------------------------------------------------


def test_the_interrupted_attempt_is_scored(db, clock):
    """FR-25: Interrupted is a terminal status, so the score is calculated."""

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    add_answer(db, attempt, question, correct)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.transitioned is True
    assert result.scoring_applied is True
    assert result.scoring_error_type is None

    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score == Decimal("2")
    assert max_score == Decimal("2")


def test_a_scoring_failure_does_not_revert_the_terminal_state(db, clock, monkeypatch):
    """The ending is durable before scoring runs, so a failure cannot undo it."""

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    add_answer(db, attempt, question, correct)

    def explode(*args, **kwargs):
        raise OfficialScoreCalculationError("scoring unavailable")

    monkeypatch.setattr(service, "calculate_official_score", explode)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    # The transition stands, and the score stays NULL for a later retry.
    assert result.transitioned is True
    assert result.scoring_applied is False
    assert result.scoring_error_type == "OfficialScoreCalculationError"
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED
    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score is None
    assert max_score is None


def test_a_retry_after_a_scoring_failure_scores_the_attempt(db, clock, monkeypatch):
    """The idempotent repeat re-runs scoring, which is what makes a retry work."""

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    add_answer(db, attempt, question, correct)

    real = service.calculate_official_score
    state = {"fail": True}

    def flaky(*args, **kwargs):
        if state["fail"]:
            raise OfficialScoreCalculationError("scoring unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(service, "calculate_official_score", flaky)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    first = process_expired_recording_interruption(db, attempt.id, now_fn=clock)
    assert first.scoring_applied is False

    # The outage is still open, so the attempt is still over budget; the retry
    # finds it already Interrupted and scores it.
    state["fail"] = False
    second = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert second.transitioned is False
    assert second.outcome is ExpiredInterruptionOutcome.ALREADY_INTERRUPTED
    assert second.scoring_applied is True
    official_score, _max_score = stored_scores(db, attempt.id)
    assert official_score == Decimal("2")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_a_repeated_run_does_not_transition_twice(db, clock):
    """A second run sees Interrupted and reports the repeat, writing nothing."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    first = process_expired_recording_interruption(db, attempt.id, now_fn=clock)
    second = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert first.transitioned is True
    assert second.transitioned is False
    assert second.outcome is ExpiredInterruptionOutcome.ALREADY_INTERRUPTED
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


def test_a_repeated_batch_run_is_idempotent(db, clock):
    """The second batch finds nothing left to finalize."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    first = process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)
    second = process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)

    assert first.transitioned_count == 1
    assert second.transitioned_count == 0
    assert second.processed_count == 0
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


def test_concurrent_runs_do_not_double_transition(db, clock):
    """Sequential repeats stand in for concurrency on SQLite.

    ``FOR UPDATE`` is a no-op here, so this proves the status re-check under the
    lock is what makes a duplicate run safe, not the lock itself. A PostgreSQL
    suite would prove the serialization.
    """

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    outcomes = [
        process_expired_recording_interruption(db, attempt.id, now_fn=clock)
        for _ in range(3)
    ]

    assert [o.transitioned for o in outcomes] == [True, False, False]
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


# ---------------------------------------------------------------------------
# The terminal timestamp (FR-26, Section 6.2)
# ---------------------------------------------------------------------------


def test_the_offline_finalization_persists_the_completion_instant(db, clock):
    """FR-26: the batch path records a server end timestamp on the ending.

    The stamp is written by the shared ``_apply_budget``, not by this service, so
    the background ending and the synchronous ending cannot disagree about when an
    ``Interrupted`` attempt ended.
    """

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.transitioned is True
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED
    assert stored_completed_at(db, attempt.id) == clock.now


def test_the_completion_instant_comes_from_the_server_clock(db, clock):
    """The instant is the injected server reading, never a client or seeded value.

    The clock is moved well past the outage start before the batch runs, so a
    stamp taken from the event log or from ``started_at`` would be a different
    value than the one asserted here.
    """

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    clock.advance(3600)

    process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    recorded = stored_completed_at(db, attempt.id)
    assert recorded == clock.now
    assert recorded != BASE
    assert recorded != attempt.started_at


def test_a_repeated_finalization_does_not_move_the_completion_instant(db, clock):
    """A second run reports the repeat and leaves the recorded ending alone."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    process_expired_recording_interruption(db, attempt.id, now_fn=clock)
    recorded = stored_completed_at(db, attempt.id)

    clock.advance(900)
    second = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert second.transitioned is False
    assert second.outcome is ExpiredInterruptionOutcome.ALREADY_INTERRUPTED
    assert stored_completed_at(db, attempt.id) == recorded


def test_a_repeated_batch_does_not_move_the_completion_instant(db, clock):
    """The whole batch is idempotent, including the terminal timestamp."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)
    recorded = stored_completed_at(db, attempt.id)

    clock.advance(600)
    process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)

    assert stored_completed_at(db, attempt.id) == recorded


def test_an_attempt_inside_the_budget_gets_no_completion_instant(db, clock):
    """A still-running attempt is never stamped, even when the batch examines it."""

    attempt = seed_attempt(db)
    go_offline(
        db,
        attempt.id,
        InterruptionSource.WEBCAM,
        seconds=INTERRUPTION_BUDGET_SECONDS,
        clock=clock,
    )

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.transitioned is False
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS
    assert stored_completed_at(db, attempt.id) is None


def test_the_completion_instant_is_durable_before_scoring_runs(db, clock, monkeypatch):
    """Scoring runs only after the ending, including its timestamp, is committed.

    The scoring call is replaced with an assertion about what is already in the
    database at that moment. If scoring ran before the commit, or before the
    stamp, this would see a running attempt or a ``NULL`` instant.
    """

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    add_answer(db, attempt, question, correct)

    observed = {}

    def inspect_committed_state(db_session, attempt_id):
        observed["status"] = stored_status(db_session, attempt_id)
        observed["completed_at"] = stored_completed_at(db_session, attempt_id)
        raise OfficialScoreCalculationError("stop here")

    monkeypatch.setattr(service, "calculate_official_score", inspect_committed_state)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.transitioned is True
    assert observed["status"] is AttemptStatus.INTERRUPTED
    assert observed["completed_at"] == clock.now


def test_a_failed_scoring_pass_leaves_the_completion_instant_in_place(db, clock, monkeypatch):
    """A scoring failure rolls back only the score, never the recorded ending."""

    attempt = seed_attempt(db)
    question, correct, _wrong = seed_scorable_question(db, attempt)
    add_answer(db, attempt, question, correct)

    def explode(*args, **kwargs):
        raise OfficialScoreCalculationError("scoring unavailable")

    monkeypatch.setattr(service, "calculate_official_score", explode)

    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert result.scoring_applied is False
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED
    assert stored_completed_at(db, attempt.id) == clock.now
    official_score, max_score = stored_scores(db, attempt.id)
    assert official_score is None
    assert max_score is None


def test_a_refused_attempt_is_never_stamped(db, clock):
    """A lifecycle refusal writes nothing, so no ending instant is invented."""

    attempt = seed_attempt(db, status=AttemptStatus.SUBMITTED)
    insert_event(
        db, attempt.id, AttemptEventType.CAMERA_STOPPED, source=InterruptionSource.WEBCAM
    )
    clock.advance(200)

    with pytest.raises(AttemptNotExpirableError):
        process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert stored_status(db, attempt.id) is AttemptStatus.SUBMITTED
    assert stored_completed_at(db, attempt.id) is None


# ---------------------------------------------------------------------------
# Lifecycle refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_non_running_attempt_is_refused(db, clock, status):
    """Every other ending is refused, so the sweep cannot re-end an attempt."""

    attempt = seed_attempt(db, status=status)
    insert_event(
        db, attempt.id, AttemptEventType.CAMERA_STOPPED, source=InterruptionSource.WEBCAM
    )
    clock.advance(200)

    with pytest.raises(AttemptNotExpirableError):
        process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    assert stored_status(db, attempt.id) is status


def test_a_missing_attempt_is_refused(db, clock):
    """An unknown id is refused rather than silently ignored."""

    with pytest.raises(service.AttemptNotFoundError):
        process_expired_recording_interruption(db, 999, now_fn=clock)


# ---------------------------------------------------------------------------
# Timeout coordination (Issue #137)
# ---------------------------------------------------------------------------


def test_the_timeout_service_does_not_time_out_an_expired_recording_attempt(
    db, clock
):
    """An expired recording interruption must not race into Timed Out.

    The timeout service refuses while a recording source is unavailable, which is
    the shape of every offline expired interruption. The attempt therefore stays
    In Progress until this sweep finalizes it as Interrupted.
    """

    from app.services.assessment_attempt_timeout import process_attempt_timeout

    attempt = seed_attempt(db)
    # The webcam drops, then the deadline passes while the candidate is absent.
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=25 * 60 + 121, clock=clock)

    timeout_result = process_attempt_timeout(db, attempt.id, now_fn=clock)
    assert timeout_result.transitioned is False
    assert stored_status(db, attempt.id) is AttemptStatus.IN_PROGRESS

    result = process_expired_recording_interruption(db, attempt.id, now_fn=clock)
    assert result.transitioned is True
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


def test_the_timeout_service_refuses_an_already_interrupted_attempt(db, clock):
    """Once this sweep has finalized the attempt, the timeout service refuses it."""

    from app.services.assessment_attempt_timeout import (
        AttemptNotExpirableError as TimeoutNotExpirableError,
        process_attempt_timeout,
    )

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)
    process_expired_recording_interruption(db, attempt.id, now_fn=clock)

    with pytest.raises(TimeoutNotExpirableError):
        process_attempt_timeout(db, attempt.id, now_fn=clock)

    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED


# ---------------------------------------------------------------------------
# Per-attempt failure isolation
# ---------------------------------------------------------------------------


def test_one_failing_attempt_does_not_stop_the_batch(db, clock, monkeypatch):
    """A failure on one attempt is isolated and the rest of the batch proceeds."""

    first = seed_attempt(db)
    second = seed_attempt(db)
    report_source_unavailable(db, first.id, InterruptionSource.WEBCAM)
    report_source_unavailable(db, second.id, InterruptionSource.WEBCAM)
    db.commit()
    clock.advance(121)

    real = service.process_expired_recording_interruption

    def flaky(db_session, attempt_id, *, now_fn=None):
        if attempt_id == first.id:
            raise RuntimeError("boom")
        return real(db_session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_expired_recording_interruption", flaky)

    batch = process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)

    assert batch.failed_attempt_ids == (first.id,)
    assert [r.attempt_id for r in batch.results] == [second.id]
    assert batch.transitioned_count == 1
    assert stored_status(db, second.id) is AttemptStatus.INTERRUPTED
    # The failed attempt is left exactly as it was, still retryable.
    assert stored_status(db, first.id) is AttemptStatus.IN_PROGRESS


def test_a_failed_attempt_is_retried_on_the_next_poll(db, clock, monkeypatch):
    """Isolation leaves the attempt retryable rather than half-written."""

    attempt = seed_attempt(db)
    go_offline(db, attempt.id, InterruptionSource.WEBCAM, seconds=121, clock=clock)

    real = service.process_expired_recording_interruption
    state = {"fail": True}

    def flaky(db_session, attempt_id, *, now_fn=None):
        if state["fail"]:
            raise RuntimeError("boom")
        return real(db_session, attempt_id, now_fn=now_fn)

    monkeypatch.setattr(service, "process_expired_recording_interruption", flaky)

    first = process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)
    assert first.failed_attempt_ids == (attempt.id,)

    state["fail"] = False
    second = process_expired_recording_interruptions(db, batch_size=10, now_fn=clock)

    assert second.transitioned_count == 1
    assert stored_status(db, attempt.id) is AttemptStatus.INTERRUPTED
