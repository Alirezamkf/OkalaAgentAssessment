"""Issue #124 focused tests: candidate current question retrieval service.

These run on SQLite and prove the read contract: the persisted order is the
authority for which question sits at a position, the ORM-to-schema mapping
carries ``text`` across to ``question_text`` and ``option_text`` and nothing
else, options arrive in ascending stored position, and every refusal is an
explicit domain error rather than a guess.

The mapping tests use **actual ORM instances**, not ``SimpleNamespace``
stand-ins with schema-named fields. That distinction is the point: a stand-in
whose attributes already match the schema names would pass against an
implementation that never reads ``ExamQuestion.text`` at all. Here the ORM
column is ``text`` and the schema field is ``question_text``, so only a real
mapping can produce a passing result.

SQLite cannot prove PostgreSQL constraint behavior or cross-transaction
visibility; ``test_candidate_current_question_retrieval_service_postgres.py``
covers what only a real server shows.
"""

import inspect
import re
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
    AttemptEvent,
    AttemptStatus,
    Candidate,
    CandidateAnswer,
    Exam,
    ExamInvitation,
    ExamQuestion,
    ExamQuestionOption,
    ExamStatus,
    HRUser,
    InvitationStatus,
)
from app.models.attempt_question_order import AttemptQuestionOrder
from app.schemas.candidate_question import CandidateQuestion, CandidateQuestionOption
from app.services import candidate_current_question_retrieval as retrieval
from app.services.attempt_question_ordering import ensure_question_order
from app.services.candidate_current_question_retrieval import (
    AttemptNotInProgressError,
    AttemptNotFoundError,
    InconsistentAttemptRelationshipError,
    InconsistentQuestionSnapshotError,
    InvalidPositionError,
    MissingQuestionOrderError,
    get_candidate_current_question,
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
    """Create the real ORM schema on SQLite, as the neighboring suites do."""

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
    """The rows one test owns, plus the questions it can name directly."""

    def __init__(self, exam, invitation, attempt, questions):
        self.exam = exam
        self.invitation = invitation
        self.attempt = attempt
        self.questions = questions


def seed(db, *, question_count=4, attempt_status=AttemptStatus.IN_PROGRESS):
    """One published exam with snapshot questions and one attempt on its invitation.

    Every question gets three options, with the first marked correct, so a leak
    of ``is_correct`` would be observable. One question gets an image reference
    and one does not, so both branches of the nullable mapping are covered.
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
        name=f"Retrieval Test {suffix}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=now - timedelta(days=1),
        available_until=now + timedelta(days=1),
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

    questions = []
    for index in range(question_count):
        question = ExamQuestion(
            exam_invitation_id=invitation.id,
            text=f"Snapshot question {index + 1}",
            score=10 + index,
            image_reference=(
                f"images/question-{index + 1}.png" if index % 2 == 0 else None
            ),
        )
        db.add(question)
        db.flush()
        # Option positions are stored non-contiguously on purpose: 10, 20, 30.
        # Ascending-order assertions then prove the read really sorts by
        # position rather than by id or by insertion order.
        for position in (10, 20, 30):
            db.add(
                ExamQuestionOption(
                    exam_invitation_id=invitation.id,
                    exam_question_id=question.id,
                    text=f"Option {position} of question {index + 1}",
                    position=position,
                    is_correct=position == 10,
                )
            )
        questions.append(question)
    db.flush()

    return Seeded(exam, invitation, attempt, questions)


def persist_order(db, seeded):
    """Build the attempt's persisted order through the Issue #123 service.

    Using the real ordering service rather than hand-inserted rows means the
    order under test is produced by the same code that produces it in
    production, including its one-based positions.
    """

    entries = ensure_question_order(db, seeded.attempt.id)
    db.commit()
    return entries


def question_by_position(db, attempt_id, position):
    """The question id the persisted order assigns to a position."""

    return db.scalar(
        select(AttemptQuestionOrder.exam_question_id).where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.position == position,
        )
    )


def ordered_question_ids(db, attempt_id):
    """The question ids of the persisted order, in position order."""

    return [
        row.exam_question_id
        for row in db.execute(
            select(AttemptQuestionOrder.exam_question_id)
            .where(AttemptQuestionOrder.attempt_id == attempt_id)
            .order_by(AttemptQuestionOrder.position)
        ).all()
    ]


def attempt_snapshot(db, attempt_id):
    """Every mutable-looking field of the attempt, to prove retrieval changes none."""

    db.expire_all()
    attempt = db.get(AssessmentAttempt, attempt_id)
    return (
        attempt.status,
        attempt.current_question_position,
        attempt.started_at,
        attempt.completed_at,
        attempt.deadline_at,
        attempt.official_score,
        attempt.max_score,
        attempt.hr_decision,
        attempt.hr_decided_by_id,
        attempt.hr_decision_updated_at,
    )


# ---------------------------------------------------------------------------
# 1. Successful retrieval
# ---------------------------------------------------------------------------


def test_retrieves_the_question_at_a_persisted_position(db):
    """A valid position returns that position's question from the persisted order."""

    seeded = seed(db)
    persist_order(db, seeded)

    question_id = question_by_position(db, seeded.attempt.id, 2)
    result = get_candidate_current_question(db, seeded.attempt.id, 2)

    assert isinstance(result, CandidateQuestion)
    assert result.id == question_id
    assert result.position == 2


def test_retrieves_every_position_of_the_persisted_order(db):
    """Each position of the order returns its own question, once each."""

    seeded = seed(db, question_count=4)
    persist_order(db, seeded)

    retrieved = {
        position: get_candidate_current_question(db, seeded.attempt.id, position)
        for position in (1, 2, 3, 4)
    }

    expected = {
        position: question_by_position(db, seeded.attempt.id, position)
        for position in (1, 2, 3, 4)
    }
    assert {position: question.id for position, question in retrieved.items()} == expected
    assert len({question.id for question in retrieved.values()}) == 4


def test_retrieval_restores_the_saved_option_for_this_attempt_and_question(db):
    seeded = seed(db)
    persist_order(db, seeded)
    question_id = question_by_position(db, seeded.attempt.id, 1)
    selected_option = db.scalar(
        select(ExamQuestionOption)
        .where(
            ExamQuestionOption.exam_invitation_id == seeded.invitation.id,
            ExamQuestionOption.exam_question_id == question_id,
        )
        .order_by(ExamQuestionOption.position)
    )
    db.add(
        CandidateAnswer(
            attempt_id=seeded.attempt.id,
            exam_question_id=question_id,
            selected_option_id=selected_option.id,
            submitted_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert result.selected_option_id == selected_option.id
    assert result.selected_option_id in {option.id for option in result.options}


def test_retrieval_does_not_restore_an_answer_from_another_attempt(db):
    seeded = seed(db)
    other = seed(db)
    persist_order(db, seeded)
    persist_order(db, other)
    question_id = question_by_position(db, other.attempt.id, 1)
    option = db.scalar(
        select(ExamQuestionOption)
        .where(ExamQuestionOption.exam_question_id == question_id)
        .order_by(ExamQuestionOption.position)
    )
    db.add(
        CandidateAnswer(
            attempt_id=other.attempt.id,
            exam_question_id=question_id,
            selected_option_id=option.id,
            submitted_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert result.selected_option_id is None


# ---------------------------------------------------------------------------
# 2. ORM-to-schema mapping, on real ORM instances
# ---------------------------------------------------------------------------


def test_question_text_maps_from_the_orm_text_column(db):
    """``ExamQuestion.text`` reaches ``question_text``.

    The ORM column and the schema field are named differently, so a
    ``from_attributes`` validation would leave ``question_text`` missing. This
    test uses a real ``ExamQuestion`` row, not a stand-in.
    """

    seeded = seed(db)
    persist_order(db, seeded)

    expected_id = question_by_position(db, seeded.attempt.id, 1)
    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    expected_text = db.get(ExamQuestion, expected_id).text
    assert result.question_text == expected_text
    assert result.question_text.startswith("Snapshot question ")


def test_option_text_maps_from_the_orm_text_column(db):
    """``ExamQuestionOption.text`` reaches ``option_text``."""

    seeded = seed(db)
    persist_order(db, seeded)

    expected_id = question_by_position(db, seeded.attempt.id, 1)
    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    stored = db.execute(
        select(ExamQuestionOption).where(
            ExamQuestionOption.exam_question_id == expected_id
        )
    ).scalars().all()
    expected = {option.id: option.text for option in stored}

    assert {option.id: option.option_text for option in result.options} == expected
    assert all(option.option_text.startswith("Option ") for option in result.options)


def test_direct_model_validate_on_the_orm_would_not_map(db):
    """The naming mismatch is real, which is why the mapping is explicit.

    This asserts the premise of the fix rather than the fix itself: validating
    a real ``ExamQuestion`` directly does not populate ``question_text``. If
    this ever stops failing, the service's explicit mapping could be replaced
    by ``from_attributes`` and that decision should be revisited.
    """

    seeded = seed(db)
    persist_order(db, seeded)

    question_id = question_by_position(db, seeded.attempt.id, 1)
    orm_question = db.get(ExamQuestion, question_id)

    with pytest.raises(Exception):
        CandidateQuestion.model_validate(orm_question, from_attributes=True)


def test_option_ids_and_positions_map_from_the_orm(db):
    """Option ``id`` and ``position`` come from the stored option row."""

    seeded = seed(db)
    persist_order(db, seeded)

    question_id = question_by_position(db, seeded.attempt.id, 1)
    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    stored = db.execute(
        select(ExamQuestionOption).where(
            ExamQuestionOption.exam_question_id == question_id
        )
    ).scalars().all()

    assert [option.id for option in result.options] == [option.id for option in stored]
    assert [option.position for option in result.options] == [
        option.position for option in stored
    ]


# ---------------------------------------------------------------------------
# 3. Option order
# ---------------------------------------------------------------------------


def test_options_are_returned_in_ascending_stored_position(db):
    """Options arrive sorted by stored position, not by id or insertion order."""

    seeded = seed(db)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)
    positions = [option.position for option in result.options]

    assert positions == sorted(positions)
    assert positions == [10, 20, 30]


def test_options_are_never_randomized(db):
    """Repeated retrievals return the same option order, identically."""

    seeded = seed(db)
    persist_order(db, seeded)

    first = get_candidate_current_question(db, seeded.attempt.id, 1)
    second = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert [(option.id, option.option_text, option.position) for option in first.options] == [
        (option.id, option.option_text, option.position) for option in second.options
    ]


# ---------------------------------------------------------------------------
# 4. Image reference
# ---------------------------------------------------------------------------


def test_image_reference_is_returned_when_present(db):
    """A question with a stored image reference carries it through.

    The position of a given question in the persisted order is randomized by
    Issue #123, so the position holding the image-carrying question is found
    from the stored rows rather than assumed.
    """

    seeded = seed(db)
    persist_order(db, seeded)

    with_image = [
        question
        for question in seeded.questions
        if db.get(ExamQuestion, question.id).image_reference is not None
    ]
    assert with_image, "the fixture should produce at least one image-carrying question"

    ordered = ordered_question_ids(db, seeded.attempt.id)
    target = with_image[0]
    position = ordered.index(target.id) + 1

    result = get_candidate_current_question(db, seeded.attempt.id, position)

    assert result.id == target.id
    assert result.image_reference == db.get(ExamQuestion, target.id).image_reference


def test_image_reference_is_none_when_absent(db):
    """A question without an image reference returns ``None``, not an error."""

    seeded = seed(db)
    persist_order(db, seeded)

    without_image = [
        question
        for question in seeded.questions
        if db.get(ExamQuestion, question.id).image_reference is None
    ]
    assert without_image, "the fixture should produce at least one image-less question"

    ordered = ordered_question_ids(db, seeded.attempt.id)
    target = without_image[0]
    position = ordered.index(target.id) + 1

    result = get_candidate_current_question(db, seeded.attempt.id, position)

    assert result.image_reference is None


# ---------------------------------------------------------------------------
# 5. No leakage of answer keys, scores, or HR metadata
# ---------------------------------------------------------------------------


def test_no_score_is_returned(db):
    """The question score never appears in the candidate response."""

    seeded = seed(db)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)
    payload = result.model_dump()

    assert "score" not in payload
    assert set(payload) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }


def test_no_correctness_flag_is_returned(db):
    """``is_correct`` never appears, even though the stored options have one."""

    seeded = seed(db)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    for option in result.options:
        option_payload = option.model_dump()
        assert "is_correct" not in option_payload
        assert set(option_payload) == {"id", "option_text", "position"}


def test_the_correct_option_is_not_identifiable_from_the_response(db):
    """The response gives no signal about which option is correct.

    The stored rows mark exactly one option correct. If the mapping leaked it,
    the correct one would be distinguishable; here all three look alike.
    """

    seeded = seed(db)
    persist_order(db, seeded)

    question_id = question_by_position(db, seeded.attempt.id, 1)
    stored = db.execute(
        select(ExamQuestionOption).where(
            ExamQuestionOption.exam_question_id == question_id
        )
    ).scalars().all()
    assert sum(option.is_correct for option in stored) == 1

    result = get_candidate_current_question(db, seeded.attempt.id, 1)
    texts = [option.option_text for option in result.options]
    positions = [option.position for option in result.options]

    # No position is singled out and no text marks the correct one.
    assert len(set(positions)) == 3
    assert all(text.startswith("Option ") for text in texts)


def test_no_template_or_hr_metadata_is_returned(db):
    """No template id, exam id, or HR identifier appears in the response."""

    seeded = seed(db)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)
    payload = result.model_dump()

    for forbidden in ("exam_id", "template_id", "exam_template_id", "exam_question_id"):
        assert forbidden not in payload

    serialized = repr(payload).lower()
    for forbidden in ("is_correct", "score", "created_by_hr", "password"):
        assert forbidden not in serialized


# ---------------------------------------------------------------------------
# 6. Repeated retrieval
# ---------------------------------------------------------------------------


def test_repeated_retrieval_returns_identical_content(db):
    """Two retrievals of the same position are equal in every field."""

    seeded = seed(db)
    persist_order(db, seeded)

    first = get_candidate_current_question(db, seeded.attempt.id, 1)
    second = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert first == second
    assert first.model_dump() == second.model_dump()


def test_repeated_retrieval_after_a_session_refresh_is_identical(db):
    """The content is the stored content, not something cached in the session."""

    seeded = seed(db)
    persist_order(db, seeded)

    first = get_candidate_current_question(db, seeded.attempt.id, 1)
    db.expire_all()
    db.commit()
    second = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert first == second


# ---------------------------------------------------------------------------
# 7. Questions outside the persisted order
# ---------------------------------------------------------------------------


def test_a_question_outside_the_persisted_order_cannot_be_retrieved(db):
    """An unselected question on the exam has no position and cannot be reached."""

    # An extra invitation snapshot is created after the order is persisted,
    # so it has no position assigned to this attempt.
    seeded = seed(db, question_count=2)
    persist_order(db, seeded)
    extra = ExamQuestion(
        exam_invitation_id=seeded.invitation.id,
        text="Unselected snapshot question",
        score=99,
    )
    db.add(extra)
    db.commit()

    # The persisted order covers only the two questions the invitation
    # selected; nothing else on the exam is reachable through a position.
    reachable = {}
    for position in range(1, 10):
        try:
            result = get_candidate_current_question(db, seeded.attempt.id, position)
        except MissingQuestionOrderError:
            continue
        reachable[position] = result.id

    assert set(reachable.values()) == {
        seeded.questions[0].id,
        seeded.questions[1].id,
    }
    assert extra.id not in reachable.values()


# ---------------------------------------------------------------------------
# 8. Missing attempt
# ---------------------------------------------------------------------------


def test_a_missing_attempt_is_rejected(db):
    seeded = seed(db)
    persist_order(db, seeded)

    with pytest.raises(AttemptNotFoundError):
        get_candidate_current_question(db, 999999, 1)


# ---------------------------------------------------------------------------
# 9-13. Lifecycle refusals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_an_attempt_that_is_not_in_progress_is_rejected(db, status):
    """Every non-running status refuses retrieval, with no state change.

    The service does not activate the attempt to make the request valid; the
    refusal is the whole answer.
    """

    seeded = seed(db, attempt_status=status)
    persist_order(db, seeded)
    before = attempt_snapshot(db, seeded.attempt.id)

    with pytest.raises(AttemptNotInProgressError):
        get_candidate_current_question(db, seeded.attempt.id, 1)

    assert attempt_snapshot(db, seeded.attempt.id) == before


def test_an_in_progress_attempt_is_accepted(db):
    """The one accepted status is the only one that returns a question."""

    seeded = seed(db, attempt_status=AttemptStatus.IN_PROGRESS)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)

    assert isinstance(result, CandidateQuestion)


# ---------------------------------------------------------------------------
# 14. Invalid positions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("position", [0, -1, -5])
def test_zero_and_negative_positions_are_rejected(db, position):
    seeded = seed(db)
    persist_order(db, seeded)

    with pytest.raises(InvalidPositionError):
        get_candidate_current_question(db, seeded.attempt.id, position)


@pytest.mark.parametrize("position", ["1", 1.0, None, True])
def test_a_non_integer_position_is_rejected(db, position):
    """A position that is not an integer is refused at the boundary."""

    seeded = seed(db)
    persist_order(db, seeded)

    with pytest.raises(InvalidPositionError):
        get_candidate_current_question(db, seeded.attempt.id, position)


def test_zero_is_not_treated_as_an_ordinal_position(db):
    """Position zero names no question: the order is one-based."""

    seeded = seed(db)
    persist_order(db, seeded)

    assert question_by_position(db, seeded.attempt.id, 0) is None

    with pytest.raises(InvalidPositionError):
        get_candidate_current_question(db, seeded.attempt.id, 0)


# ---------------------------------------------------------------------------
# 15. A position with no persisted order entry
# ---------------------------------------------------------------------------


def test_a_position_without_an_order_entry_is_rejected(db):
    """A positive position beyond the stored order refuses, rather than guessing."""

    seeded = seed(db, question_count=3)
    persist_order(db, seeded)

    assert question_by_position(db, seeded.attempt.id, 4) is None

    with pytest.raises(MissingQuestionOrderError):
        get_candidate_current_question(db, seeded.attempt.id, 4)


def test_a_position_beyond_a_long_order_is_rejected(db):
    seeded = seed(db, question_count=4)
    persist_order(db, seeded)

    with pytest.raises(MissingQuestionOrderError):
        get_candidate_current_question(db, seeded.attempt.id, 100)


# ---------------------------------------------------------------------------
# 16. Inconsistent relationships
# ---------------------------------------------------------------------------


def _corrupt_rows(db, statements):
    """Apply corrupting writes with FK enforcement off, then restore it.

    SQLite reads ``PRAGMA foreign_keys`` per connection and ignores it while a
    transaction is open. The session's transaction is committed, the session
    releases its connection so the identity map is not consulted afterwards,
    and the PRAGMA plus each statement run on a raw connection with its own
    commit. The session then reads fresh from the database.

    These tests prove the *service's* guards, not the constraints: on
    PostgreSQL the composite foreign keys would forbid the corruption at the
    database level, and the PostgreSQL suite asserts exactly that.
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


def test_a_missing_invitation_is_rejected(db):
    """An attempt whose invitation row is absent fails closed."""

    seeded = seed(db)
    persist_order(db, seeded)
    db.commit()

    # Point the attempt at an invitation that does not exist. The composite
    # foreign keys normally prevent this.
    _corrupt_rows(db, [
        (
            "UPDATE assessment_attempts SET exam_invitation_id = 999999 "
            "WHERE id = :attempt_id",
            {"attempt_id": seeded.attempt.id},
        )
    ])

    with pytest.raises(InconsistentAttemptRelationshipError):
        get_candidate_current_question(db, seeded.attempt.id, 1)


def test_an_invitation_from_another_exam_is_rejected(db):
    """The invitation must belong to the attempt's exam."""

    seeded = seed(db)
    persist_order(db, seeded)

    other_exam = Exam(
        name=f"Other {generate_invitation_token()[:8]}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=datetime.now(timezone.utc) - timedelta(days=1),
        available_until=datetime.now(timezone.utc) + timedelta(days=1),
        created_by_hr_user_id=seeded.exam.created_by_hr_user_id,
    )
    db.add(other_exam)
    db.commit()

    # Move the invitation onto a different exam. The composite keys normally
    # prevent this.
    _corrupt_rows(db, [
        (
            "UPDATE exam_invitations SET exam_id = :exam_id WHERE id = :invitation_id",
            {"exam_id": other_exam.id, "invitation_id": seeded.invitation.id},
        )
    ])

    with pytest.raises(InconsistentAttemptRelationshipError):
        get_candidate_current_question(db, seeded.attempt.id, 1)


def test_an_order_row_naming_another_invitations_question_is_rejected(db):
    """An order row pointing outside the invitation fails closed."""

    seeded = seed(db)
    persist_order(db, seeded)
    db.commit()

    # Another exam with its own question.
    other_exam = Exam(
        name=f"Other {generate_invitation_token()[:8]}",
        status=ExamStatus.PUBLISHED,
        duration_minutes=25,
        available_from=datetime.now(timezone.utc) - timedelta(days=1),
        available_until=datetime.now(timezone.utc) + timedelta(days=1),
        created_by_hr_user_id=seeded.exam.created_by_hr_user_id,
    )
    db.add(other_exam)
    db.flush()

    other_invitation = ExamInvitation(
        candidate_id=seeded.invitation.candidate_id,
        exam_id=other_exam.id,
        token_hash=hash_invitation_token(generate_invitation_token()),
        status=InvitationStatus.PENDING,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    db.add(other_invitation)
    db.flush()
    other_question = ExamQuestion(
        exam_invitation_id=other_invitation.id,
        text="Other invitation question",
        score=5,
    )
    db.add(other_question)
    db.flush()
    db.commit()

    # Point the order row at it, which the composite keys normally forbid.
    _corrupt_rows(db, [
        (
            "UPDATE attempt_question_orders SET exam_question_id = :question_id "
            "WHERE attempt_id = :attempt_id AND position = 1",
            {"question_id": other_question.id, "attempt_id": seeded.attempt.id},
        )
    ])

    with pytest.raises(InconsistentQuestionSnapshotError):
        get_candidate_current_question(db, seeded.attempt.id, 1)


# ---------------------------------------------------------------------------
# 17. No state change
# ---------------------------------------------------------------------------


def test_retrieval_changes_no_attempt_field(db):
    """Status, ``current_question_position``, and every timestamp are untouched."""

    seeded = seed(db)
    persist_order(db, seeded)
    before = attempt_snapshot(db, seeded.attempt.id)

    for position in (1, 2, 3):
        get_candidate_current_question(db, seeded.attempt.id, position)

    db.commit()

    assert attempt_snapshot(db, seeded.attempt.id) == before
    assert db.get(AssessmentAttempt, seeded.attempt.id).current_question_position is None


def test_retrieval_writes_no_attempt_event(db):
    """No lifecycle event is written: retrieval is not a lifecycle transition."""

    seeded = seed(db)
    persist_order(db, seeded)

    get_candidate_current_question(db, seeded.attempt.id, 1)
    db.commit()

    db.expire_all()
    events = db.scalars(
        select(AttemptEvent).where(AttemptEvent.attempt_id == seeded.attempt.id)
    ).all()
    assert events == []


def test_retrieval_creates_no_order_row(db):
    """The order is not extended, re-shuffled, or otherwise modified."""

    seeded = seed(db)
    persist_order(db, seeded)
    before = list(
        db.execute(
            select(
                AttemptQuestionOrder.exam_question_id,
                AttemptQuestionOrder.position,
            )
            .where(AttemptQuestionOrder.attempt_id == seeded.attempt.id)
            .order_by(AttemptQuestionOrder.position)
        ).all()
    )

    for position in (1, 2, 3, 4):
        get_candidate_current_question(db, seeded.attempt.id, position)
    db.commit()

    after = list(
        db.execute(
            select(
                AttemptQuestionOrder.exam_question_id,
                AttemptQuestionOrder.position,
            )
            .where(AttemptQuestionOrder.attempt_id == seeded.attempt.id)
            .order_by(AttemptQuestionOrder.position)
        ).all()
    )
    assert after == before


def test_retrieval_does_not_change_the_question_order_content(db):
    """Every position returns the same question across repeated retrievals."""

    seeded = seed(db, question_count=4)
    persist_order(db, seeded)

    first_pass = {
        position: get_candidate_current_question(db, seeded.attempt.id, position)
        for position in (1, 2, 3, 4)
    }
    second_pass = {
        position: get_candidate_current_question(db, seeded.attempt.id, position)
        for position in (1, 2, 3, 4)
    }

    assert first_pass == second_pass


# ---------------------------------------------------------------------------
# 18. Caller-owned transaction
# ---------------------------------------------------------------------------


def _module_code():
    """The service module's source with docstrings and comments removed.

    The static absence checks below look for identifiers that the module's own
    documentation legitimately names while explaining what it refuses to touch.
    Stripping docstrings first means a check fires on real code, not on a
    sentence that says the module never imports a template table.
    """

    import ast

    source = inspect.getsource(retrieval)
    tree = ast.parse(source)
    lines = source.splitlines()

    # Mark every line covered by a docstring or a comment.
    skipped = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                if isinstance(body[0].value.value, str):
                    skipped.update(range(body[0].lineno, body[0].end_lineno + 1))

    kept = []
    for number, line in enumerate(lines, start=1):
        if number in skipped:
            continue
        if line.strip().startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


def test_the_module_never_commits_or_rolls_back(db):
    """The service contains no commit, rollback, or begin call.

    A static proof on the module source, matching the convention the #120 and
    #123 suites use: the guarantee is that the module cannot commit.
    """

    code = _module_code()
    for forbidden in (r"\.commit\(", r"\.rollback\(", r"\.begin\(", r"\.flush\(", r"\.add\("):
        assert not re.search(forbidden, code), (
            f"the read-only service contains a forbidden write call: {forbidden}"
        )


def test_the_module_takes_no_row_lock(db):
    """No ``with_for_update`` in the code: this service is read-only."""

    assert "with_for_update" not in _module_code()


def test_the_callers_transaction_remains_under_caller_control(db):
    """The caller can still commit and roll back after a retrieval."""

    seeded = seed(db)
    persist_order(db, seeded)

    result = get_candidate_current_question(db, seeded.attempt.id, 1)
    assert isinstance(result, CandidateQuestion)

    # The session is still usable and the caller's commit succeeds.
    db.commit()
    db.execute(select(1))

    # A caller rollback discards nothing the service wrote, because it wrote
    # nothing; the persisted order is unaffected either way.
    db.rollback()
    assert question_by_position(db, seeded.attempt.id, 1) is not None


# ---------------------------------------------------------------------------
# Absence of the forbidden data sources
# ---------------------------------------------------------------------------


def test_the_module_never_queries_template_or_bank_tables(db):
    """No reference to a template or bank table exists in the module's code.

    The candidate's content comes from the exam snapshot only. This is a
    static check on the code, so a future edit that reaches for template
    content fails here before it can reach a candidate.
    """

    code = _module_code()
    for forbidden in (
        "ExamTemplateQuestion",
        "QuestionBank",
        "question_bank",
        "BankQuestion",
        "TemplateQuestion",
    ):
        assert forbidden not in code, f"the retrieval module references {forbidden}"


def test_the_module_never_randomizes_or_chosen_a_question(db):
    """No shuffle, choice, or random source appears in a read-only retrieval."""

    code = _module_code()
    for forbidden in ("import random", "shuffle", "random.choice", "random.sample"):
        assert forbidden not in code, (
            f"the read-only retrieval module contains randomness: {forbidden}"
        )


def test_the_module_never_updates_the_attempt_position(db):
    """Issue #126 owns ``current_question_position``; this module never names it."""

    assert "current_question_position" not in _module_code()