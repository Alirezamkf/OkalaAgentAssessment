"""Issue #123 focused tests: attempt question ordering service.

These run on SQLite and prove the service logic: generation from the
invitation's selected subset, exact-once assignment, one-based positions,
the once-only rule across repeated calls and re-entry, option order
preservation, empty and invalid selections, relationship validation, and
transaction ownership. They do **not** prove PostgreSQL row-lock serialization
or the composite foreign-key behavior, because SQLite ignores ``SELECT ... FOR
UPDATE`` and enforces only a subset of the constraints; that is what
``test_attempt_question_ordering_service_postgres.py`` is for.

PRD rules under test: FR-05 (randomized question order), FR-13 (the candidate
receives only the exam snapshot; no answer key, no template content), and the
once-per-attempt presentation rule the issue states. The service never
activates an attempt, never touches ``current_question_position``, and never
reads ``ExamQuestionOption``; several tests assert those absences directly.
"""

import traceback
from collections import Counter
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
    Exam,
    ExamInvitation,
    ExamInvitationQuestion,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.services import attempt_question_ordering as ordering
from app.services.attempt_question_ordering import (
    AttemptNotFoundError,
    EmptySelectionError,
    InconsistentAttemptRelationshipError,
    InconsistentQuestionSnapshotError,
    QuestionOrderEntry,
    ensure_question_order,
)
from app.services.invitation_token import generate_invitation_token, hash_invitation_token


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

    This mirrors ``test_assessment_startup_orchestration_service.py``: the JSONB
    server default and the partial unique index are not expressible on SQLite,
    so they are set aside for the duration of ``create_all`` and restored
    afterwards. The real migrated schema is exercised by the PostgreSQL suite.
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
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    _create_schema(engine)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


class Seeded:
    """The rows one test owns, so an assertion can name them directly."""

    def __init__(self, exam, invitation, attempt, selected_questions):
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.selected_questions = selected_questions


def seed(
    db,
    *,
    question_count=4,
    unselected_count=0,
    attempt_status=AttemptStatus.NOT_STARTED,
    selected=True,
):
    """Create one exam with snapshot questions and one attempt for the invitation.

    ``question_count`` questions are created on the exam snapshot. With
    ``selected=True`` (the default) the first ``question_count`` of them are
    selected for the invitation; ``unselected_count`` extra questions are
    created on the same exam and deliberately left unselected, which is what
    the "no unselected question appears" test needs. With ``selected=False``
    nothing is selected at all, which is the empty-selection case.
    """

    suffix = generate_invitation_token()[:12]
    now = datetime.now(timezone.utc)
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
        name=f"Ordering Test {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=now - timedelta(days=1),
        available_until=now + timedelta(days=1),
        created_by_hr_user_id=hr.id,
    )
    db.add(exam)
    db.flush()

    questions = []
    for index in range(question_count + unselected_count):
        question = ExamQuestion(
            exam_id=exam.id,
            text=f"Question {index + 1}",
            score=10,
        )
        db.add(question)
        db.flush()
        # Options in a fixed, distinct order: the option-order test asserts
        # the stored order is untouched, and a uniform position would not
        # prove anything.
        for position in (1, 2, 3):
            db.add(
                ExamQuestionOption(
                    exam_question_id=question.id,
                    text=f"Option {position} of question {index + 1}",
                    position=position,
                    is_correct=position == 1,
                )
            )
        questions.append(question)
    db.flush()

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
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.PENDING,
        created_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
        identity_verified_at=None,
        identity_locked_until=None,
    )
    db.add(invitation)
    db.flush()

    attempt = AssessmentAttempt(
        exam_id=exam.id,
        candidate_id=candidate.id,
        exam_invitation_id=invitation.id,
        status=attempt_status,
    )
    db.add(attempt)
    db.flush()

    selected_questions = questions[:question_count] if selected else []
    for question in selected_questions:
        db.add(
            ExamInvitationQuestion(
                exam_invitation_id=invitation.id,
                exam_question_id=question.id,
                exam_id=exam.id,
            )
        )
    db.flush()

    return Seeded(exam, invitation, attempt, selected_questions)


def order_rows(db, attempt_id):
    """Read the persisted order back from the database, not the identity map."""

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


def option_order(db, exam):
    """The stored option order of every question on the exam, keyed by question."""

    db.expire_all()
    rows = db.execute(
        select(
            ExamQuestionOption.exam_question_id,
            ExamQuestionOption.id,
            ExamQuestionOption.position,
        )
        .order_by(ExamQuestionOption.exam_question_id, ExamQuestionOption.position)
    ).all()
    grouped: dict[int, list[tuple[int, int]]] = {}
    for question_id, option_id, position in rows:
        grouped.setdefault(question_id, []).append((option_id, position))
    return grouped


def attempt_status_of(db, attempt_id):
    db.expire_all()
    return db.get(AssessmentAttempt, attempt_id).status


def current_position_of(db, attempt_id):
    db.expire_all()
    return db.get(AssessmentAttempt, attempt_id).current_question_position


# ---------------------------------------------------------------------------
# 1. Successful generation from the invitation's selected subset
# ---------------------------------------------------------------------------


def test_generates_an_order_from_the_selected_subset(db):
    """Every selected question is assigned exactly once, one-based."""

    seeded = seed(db, question_count=4)

    entries = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    assert len(entries) == 4
    assert sorted(entry.position for entry in entries) == [1, 2, 3, 4]
    assert {entry.exam_question_id for entry in entries} == {
        question.id for question in seeded.selected_questions
    }

    stored = order_rows(db, seeded.attempt.id)
    assert [row.position for row in stored] == [1, 2, 3, 4]
    assert sorted(row.exam_question_id for row in stored) == sorted(
        question.id for question in seeded.selected_questions
    )


def test_no_unselected_question_appears_in_the_order(db):
    """The order is built from the selection, never from the whole exam."""

    seeded = seed(db, question_count=3, unselected_count=2)

    entries = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    selected_ids = {question.id for question in seeded.selected_questions}
    assert {entry.exam_question_id for entry in entries} == selected_ids
    stored = order_rows(db, seeded.attempt.id)
    assert len(stored) == 3
    assert {row.exam_question_id for row in stored} == selected_ids


def test_positions_are_one_based_and_contiguous(db):
    """Positions are exactly ``1..n`` with no gaps and no zeros."""

    seeded = seed(db, question_count=5)

    entries = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    positions = sorted(entry.position for entry in entries)
    assert positions == [1, 2, 3, 4, 5]
    assert all(position >= 1 for position in positions)


def test_order_is_a_random_permutation_not_the_selection_order(db):
    """The persisted order is a permutation of the selection.

    No particular permutation is asserted: the requirement is that every
    selected question appears exactly once and the positions are one-based.
    That the order is not simply the insertion order is checked statistically
    across several attempts, because a single sample could coincidentally
    match.
    """

    mismatches = 0
    trials = 12
    for _ in range(trials):
        seeded = seed(db, question_count=5)
        selection_order = [question.id for question in seeded.selected_questions]
        entries = ensure_question_order(db, seeded.attempt.id)
        db.commit()
        presented = [entry.exam_question_id for entry in sorted(entries, key=lambda e: e.position)]
        if presented != selection_order:
            mismatches += 1

    # A fixed-order implementation would never mismatch; the probability that
    # 12 independent uniform shuffles all match the insertion order is
    # (1/5!)^12, which is effectively zero.
    assert mismatches > 0


# ---------------------------------------------------------------------------
# 2. Once-only: repeated calls and re-entry
# ---------------------------------------------------------------------------


def test_repeated_call_returns_the_exact_persisted_order(db):
    """The second call reads the persisted rows and writes nothing.

    Neither side of the comparison is sorted: the contract is that the first
    call and any repeated call return the *same ordered list*, so both must
    already be in position order. Sorting either side here would hide exactly
    the inconsistency this guards against.
    """

    seeded = seed(db, question_count=4)

    first = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    second = ensure_question_order(db, seeded.attempt.id)
    db.commit()
    after = order_rows(db, seeded.attempt.id)

    assert first == second
    assert [
        (entry.exam_question_id, entry.position) for entry in after
    ] == [(entry.exam_question_id, entry.position) for entry in first]


def test_first_call_returns_ascending_positions(db):
    """The first call's returned list is already in position order.

    This is the return-order regression: ``_generate_order`` previously
    returned entries in selection order while the persisted-read path returned
    them ordered by position, so the first call's list could differ from every
    later call's even though the stored rows were identical. The public
    contract promises position order on every call, and that promise must hold
    on the generating call itself, not only on repeated ones.
    """

    seeded = seed(db, question_count=5)

    first = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    positions = [entry.position for entry in first]
    assert positions == sorted(positions)
    assert positions == [1, 2, 3, 4, 5]


def test_first_call_equals_the_persisted_rows(db):
    """The first call's list is exactly the stored order, row for row.

    The persisted read is ordered by position, so comparing the first call's
    unsorted output against it proves the returned list matches storage
    directly. No sorting on either side.
    """

    seeded = seed(db, question_count=4)

    first = ensure_question_order(db, seeded.attempt.id)
    db.commit()
    stored = order_rows(db, seeded.attempt.id)

    assert [(entry.exam_question_id, entry.position) for entry in first] == [
        (row.exam_question_id, row.position) for row in stored
    ]


def test_reentry_preserves_the_same_order(db):
    """A re-entered attempt (In Progress) is not re-shuffled."""

    seeded = seed(db, question_count=4)

    first = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    # Simulate re-entry: the attempt has moved on, the order must not change.
    seeded.attempt.status = AttemptStatus.IN_PROGRESS
    db.commit()

    again = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    assert again == first


def test_repeated_call_writes_no_rows(db):
    """The repeat path adds nothing to the table."""

    seeded = seed(db, question_count=3)

    ensure_question_order(db, seeded.attempt.id)
    db.commit()
    count_before = len(order_rows(db, seeded.attempt.id))

    ensure_question_order(db, seeded.attempt.id)
    db.commit()

    assert len(order_rows(db, seeded.attempt.id)) == count_before


# ---------------------------------------------------------------------------
# 3. Option order preservation
# ---------------------------------------------------------------------------


def test_option_order_is_unchanged_by_ordering(db):
    """The service never reads or writes options; the stored order is untouched."""

    seeded = seed(db, question_count=3)
    before = option_order(db, seeded.exam)

    ensure_question_order(db, seeded.attempt.id)
    db.commit()

    after = option_order(db, seeded.exam)
    assert after == before
    # And the snapshot rows themselves are byte-identical in content.
    db.expire_all()
    for question in seeded.exam.exam_questions:
        stored = sorted(question.options, key=lambda option: option.position)
        assert [(option.id, option.position) for option in stored] == before[question.id]


# ---------------------------------------------------------------------------
# 4. Empty and invalid selections
# ---------------------------------------------------------------------------


def test_empty_selection_is_refused(db):
    """An invitation with no selected questions has no order to generate."""

    seeded = seed(db, question_count=3, selected=False)

    with pytest.raises(EmptySelectionError):
        ensure_question_order(db, seeded.attempt.id)

    assert order_rows(db, seeded.attempt.id) == []


def test_missing_attempt_is_refused(db):
    seeded = seed(db, question_count=1)

    with pytest.raises(AttemptNotFoundError):
        ensure_question_order(db, 999999)


def _corrupt_rows(db, statements):
    """Apply corrupting writes with FK enforcement off, then restore it.

    SQLite reads ``PRAGMA foreign_keys`` per connection and ignores it while a
    transaction is open. The session's transaction is committed, the session
    releases its connection, and the PRAGMA plus each corrupting statement run
    on raw connections with their own commits. The session then starts fresh
    with enforcement back on. The tests that use this are proving the
    *service's* guards, not the constraints: on PostgreSQL the composite
    foreign keys would forbid the corruption at the database level, and the
    PostgreSQL suite asserts exactly that.
    """

    db.commit()
    db.close()
    raw = db.bind.raw_connection()
    try:
        cursor = raw.cursor()
        cursor.execute("PRAGMA foreign_keys=OFF")
        for statement, parameters in statements:
            cursor.execute(statement, parameters)
            raw.commit()
        cursor.execute("PRAGMA foreign_keys=ON")
        raw.commit()
        cursor.close()
    finally:
        raw.close()


def test_selected_question_from_another_exam_is_refused(db):
    """A selection pointing outside the attempt's exam fails closed.

    The composite foreign keys normally prevent this. The guard is tested at
    the selection level: a selection row that names a question of a different
    exam is refused before any order row is written.
    """

    seeded = seed(db, question_count=2)

    # A second exam with its own snapshot question.
    suffix = generate_invitation_token()[:12]
    now = datetime.now(timezone.utc)
    hr = HRUser(
        username=f"hr-other-{suffix}",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(hr)
    db.flush()
    other_exam = Exam(
        name=f"Other Exam {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=now - timedelta(days=1),
        available_until=now + timedelta(days=1),
        created_by_hr_user_id=hr.id,
    )
    db.add(other_exam)
    db.flush()
    other_question = ExamQuestion(exam_id=other_exam.id, text="Other", score=5)
    db.add(other_question)
    db.flush()
    db.commit()

    selection_id = db.scalar(
        select(ExamInvitationQuestion.id).where(
            ExamInvitationQuestion.exam_invitation_id == seeded.invitation.id
        )
    )

    _corrupt_rows(db, [
        (
            "UPDATE exam_invitation_questions "
            "SET exam_question_id = :question_id, exam_id = :exam_id "
            "WHERE id = :selection_id",
            {
                "question_id": other_question.id,
                "exam_id": other_exam.id,
                "selection_id": selection_id,
            },
        )
    ])

    with pytest.raises(InconsistentQuestionSnapshotError):
        ensure_question_order(db, seeded.attempt.id)

    assert order_rows(db, seeded.attempt.id) == []


def test_missing_selected_question_is_refused(db):
    """A selection naming a question that does not exist fails closed."""

    seeded = seed(db, question_count=2)
    db.commit()

    selection_id = db.scalar(
        select(ExamInvitationQuestion.id).where(
            ExamInvitationQuestion.exam_invitation_id == seeded.invitation.id
        )
    )

    _corrupt_rows(db, [
        (
            "UPDATE exam_invitation_questions SET exam_question_id = 999999 "
            "WHERE id = :selection_id",
            {"selection_id": selection_id},
        )
    ])

    with pytest.raises(InconsistentQuestionSnapshotError):
        ensure_question_order(db, seeded.attempt.id)

    assert order_rows(db, seeded.attempt.id) == []


# ---------------------------------------------------------------------------
# 5. Attempt/invitation relationship validation
# ---------------------------------------------------------------------------


def test_attempt_pointing_at_another_invitation_is_refused(db):
    """The attempt must belong to the invitation being ordered.

    The attempt's composite foreign keys would forbid repointing it at a
    different invitation in the same row, so the corruption is applied with
    FK enforcement off, on the raw connection. The service's revalidation is
    what must refuse.
    """

    seeded = seed(db, question_count=2)
    db.commit()

    now = datetime.now(timezone.utc)
    other_candidate = Candidate(
        first_name="Omid",
        last_name="Rezaei",
        email=f"other-{generate_invitation_token()[:8]}@example.com",
        phone="+989120000000",
    )
    db.add(other_candidate)
    db.flush()
    other_invitation = ExamInvitation(
        candidate_id=other_candidate.id,
        exam_id=seeded.exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.PENDING,
        created_at=now - timedelta(days=1),
        expires_at=now + timedelta(days=1),
    )
    db.add(other_invitation)
    db.flush()
    db.commit()

    _corrupt_rows(db, [
        (
            "UPDATE assessment_attempts SET exam_invitation_id = :invitation_id "
            "WHERE id = :attempt_id",
            {
                "invitation_id": other_invitation.id,
                "attempt_id": seeded.attempt.id,
            },
        )
    ])

    with pytest.raises(InconsistentAttemptRelationshipError):
        ensure_question_order(db, seeded.attempt.id)

    assert order_rows(db, seeded.attempt.id) == []


def test_attempt_candidate_mismatch_is_refused(db):
    """The attempt and invitation must name the same candidate."""

    seeded = seed(db, question_count=2)
    db.commit()

    other_candidate = Candidate(
        first_name="Leila",
        last_name="Karimi",
        email=f"leila-{generate_invitation_token()[:8]}@example.com",
        phone="+989130000000",
    )
    db.add(other_candidate)
    db.flush()
    db.commit()

    _corrupt_rows(db, [
        (
            "UPDATE assessment_attempts SET candidate_id = :candidate_id "
            "WHERE id = :attempt_id",
            {
                "candidate_id": other_candidate.id,
                "attempt_id": seeded.attempt.id,
            },
        )
    ])

    with pytest.raises(InconsistentAttemptRelationshipError):
        ensure_question_order(db, seeded.attempt.id)

    assert order_rows(db, seeded.attempt.id) == []


# ---------------------------------------------------------------------------
# 6. Absence proofs: lifecycle, position, answers
# ---------------------------------------------------------------------------


def test_ordering_does_not_change_the_attempt_status(db):
    """The service never activates or transitions an attempt."""

    seeded = seed(db, question_count=2)

    ensure_question_order(db, seeded.attempt.id)
    db.commit()

    assert attempt_status_of(db, seeded.attempt.id) is AttemptStatus.NOT_STARTED


def test_ordering_does_not_touch_current_question_position(db):
    """Issue #126 owns ``current_question_position``; this service leaves it null."""

    seeded = seed(db, question_count=2)

    ensure_question_order(db, seeded.attempt.id)
    db.commit()

    assert current_position_of(db, seeded.attempt.id) is None


def test_ordering_writes_no_attempt_event(db):
    """No lifecycle event is written; ordering is not a lifecycle transition."""

    seeded = seed(db, question_count=2)

    ensure_question_order(db, seeded.attempt.id)
    db.commit()

    db.expire_all()
    events = db.scalars(
        select(AttemptEvent).where(AttemptEvent.attempt_id == seeded.attempt.id)
    ).all()
    assert events == []


def test_order_entries_carry_no_answer_data(db):
    """The returned entries carry identity and position only."""

    seeded = seed(db, question_count=2)

    entries = ensure_question_order(db, seeded.attempt.id)
    db.commit()

    for entry in entries:
        assert isinstance(entry, QuestionOrderEntry)
        assert set(entry.__dataclass_fields__) == {"exam_question_id", "position"}


# ---------------------------------------------------------------------------
# 7. Transaction ownership
# ---------------------------------------------------------------------------


def test_service_never_commits_or_rolls_back(db):
    """The service contains no commit, rollback, or begin call.

    This is a static proof on the module source, matching the convention the
    #120 suite uses: the guarantee is that the module cannot commit, so the
    test reads the source rather than relying on runtime observation.
    """

    import inspect
    import re

    source = inspect.getsource(ordering)
    # Strip docstrings and comments before searching for calls.
    code = "\n".join(
        line
        for line in source.splitlines()
        if not line.strip().startswith("#")
    )
    for forbidden in (r"\.commit\(", r"\.rollback\(", r"\.begin\("):
        assert not re.search(forbidden, code), (
            f"the service module contains a forbidden call: {forbidden}"
        )


def test_caller_rollback_discards_a_generated_order(db):
    """A caller rollback leaves the attempt with no order at all."""

    seeded = seed(db, question_count=3)

    with Session(db.bind) as session:
        entries = ensure_question_order(session, seeded.attempt.id)
        assert len(entries) == 3
        session.rollback()

    assert order_rows(db, seeded.attempt.id) == []


def test_a_domain_refusal_leaves_the_transaction_usable(db):
    """A refused order does not poison the caller's session."""

    seeded = seed(db, question_count=2, selected=False)

    with pytest.raises(EmptySelectionError):
        ensure_question_order(db, seeded.attempt.id)

    # The session can still be used.
    db.execute(select(1))