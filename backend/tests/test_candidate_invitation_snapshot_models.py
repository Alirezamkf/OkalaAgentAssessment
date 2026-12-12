"""Database constraints for invitation-owned Candidate Snapshot rows."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
from app.models.assessment_attempt import AssessmentAttempt
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate import Candidate
from app.models.candidate_answer import CandidateAnswer
from app.models.exam import Exam, ExamStatus
from app.models.exam_invitation import ExamInvitation, InvitationStatus
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.models.exam_template import ExamTemplate
from app.models.hr_user import HRUser


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    tables = [
        HRUser.__table__,
        ExamTemplate.__table__,
        Candidate.__table__,
        Exam.__table__,
        ExamQuestion.__table__,
        ExamQuestionOption.__table__,
        ExamInvitation.__table__,
        AssessmentAttempt.__table__,
        AttemptQuestionOrder.__table__,
        CandidateAnswer.__table__,
    ]
    Base.metadata.create_all(engine, tables=tables)
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def create_invitation_pair(session: Session):
    user = HRUser(
        id=1,
        username="snapshot-hr",
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    candidate = Candidate(
        id=1,
        first_name="Test",
        last_name="Candidate",
        email="candidate@example.com",
    )
    now = datetime.now(timezone.utc)
    exam = Exam(
        id=1,
        name="Snapshot exam",
        status=ExamStatus.CREATED,
        duration_minutes=25,
        available_from=now,
        available_until=now + timedelta(days=1),
        created_by_hr_user_id=user.id,
    )
    session.add_all([user, candidate, exam])
    session.flush()

    invitations = [
        ExamInvitation(
            id=invitation_id,
            candidate_id=candidate.id,
            exam_id=exam.id,
            token_hash=f"token-hash-{invitation_id}",
            status=InvitationStatus.PENDING,
            created_at=now,
            expires_at=now + timedelta(days=1),
        )
        for invitation_id in (1, 2)
    ]
    session.add_all(invitations)
    session.flush()
    return candidate, exam, invitations


def create_snapshot(
    session: Session,
    invitation: ExamInvitation,
    *,
    question_id: int,
    option_id: int,
) -> tuple[ExamQuestion, ExamQuestionOption]:
    question = ExamQuestion(
        id=question_id,
        exam_invitation_id=invitation.id,
        text="Snapshot question",
        score=5,
    )
    option = ExamQuestionOption(
        id=option_id,
        exam_invitation_id=invitation.id,
        exam_question_id=question.id,
        text="Snapshot option",
        position=1,
        is_correct=True,
    )
    session.add_all([question, option])
    session.flush()
    return question, option


def create_attempt(
    session: Session,
    invitation: ExamInvitation,
    attempt_id: int,
) -> AssessmentAttempt:
    attempt = AssessmentAttempt(
        id=attempt_id,
        exam_invitation_id=invitation.id,
        candidate_id=invitation.candidate_id,
        exam_id=invitation.exam_id,
    )
    session.add(attempt)
    session.flush()
    return attempt


def test_snapshot_tables_are_invitation_owned_and_legacy_join_is_removed(db: Session):
    inspector = inspect(db.get_bind())
    question_columns = {column["name"] for column in inspector.get_columns("exam_questions")}
    assert "exam_invitation_id" in question_columns
    assert "exam_id" not in question_columns
    assert "exam_invitation_questions" not in inspector.get_table_names()

    candidate, exam, invitations = create_invitation_pair(db)
    first_question, first_option = create_snapshot(
        db, invitations[0], question_id=1, option_id=1
    )
    second_question, second_option = create_snapshot(
        db, invitations[1], question_id=2, option_id=2
    )
    db.commit()

    assert first_question.text == second_question.text
    assert first_option.text == second_option.text
    assert first_question.id != second_question.id
    assert first_option.id != second_option.id
    assert [question.id for question in invitations[0].questions] == [first_question.id]
    assert [question.id for question in invitations[1].questions] == [second_question.id]
    assert candidate.id == exam.invitations[0].candidate_id


def test_attempt_order_rejects_question_owned_by_another_invitation(db: Session):
    _, _, invitations = create_invitation_pair(db)
    wrong_question, _ = create_snapshot(
        db, invitations[1], question_id=2, option_id=2
    )
    attempt = create_attempt(db, invitations[0], attempt_id=1)
    db.add(
        AttemptQuestionOrder(
            id=1,
            attempt_id=attempt.id,
            exam_invitation_id=invitations[0].id,
            exam_question_id=wrong_question.id,
            position=1,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()


def test_snapshot_option_must_match_question_invitation(db: Session):
    _, _, invitations = create_invitation_pair(db)
    question, _ = create_snapshot(
        db, invitations[0], question_id=1, option_id=1
    )
    db.add(
        ExamQuestionOption(
            id=2,
            exam_invitation_id=invitations[1].id,
            exam_question_id=question.id,
            text="Wrong owner",
            position=2,
            is_correct=False,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()


def test_candidate_answer_rejects_option_from_another_snapshot_question(db: Session):
    _, _, invitations = create_invitation_pair(db)
    first_question, _ = create_snapshot(
        db, invitations[0], question_id=1, option_id=1
    )
    _, foreign_option = create_snapshot(
        db, invitations[1], question_id=2, option_id=2
    )
    attempt = create_attempt(db, invitations[0], attempt_id=1)
    db.add(
        AttemptQuestionOrder(
            id=1,
            attempt_id=attempt.id,
            exam_invitation_id=invitations[0].id,
            exam_question_id=first_question.id,
            position=1,
        )
    )
    db.flush()
    db.add(
        CandidateAnswer(
            id=1,
            attempt_id=attempt.id,
            exam_question_id=first_question.id,
            selected_option_id=foreign_option.id,
        )
    )

    with pytest.raises(IntegrityError):
        db.flush()


def test_candidate_answer_remains_unique_per_attempt_snapshot_question(db: Session):
    _, _, invitations = create_invitation_pair(db)
    question, option = create_snapshot(
        db, invitations[0], question_id=1, option_id=1
    )
    attempt = create_attempt(db, invitations[0], attempt_id=1)
    db.add(
        AttemptQuestionOrder(
            id=1,
            attempt_id=attempt.id,
            exam_invitation_id=invitations[0].id,
            exam_question_id=question.id,
            position=1,
        )
    )
    db.flush()
    db.add_all(
        [
            CandidateAnswer(
                id=1,
                attempt_id=attempt.id,
                exam_question_id=question.id,
                selected_option_id=option.id,
            ),
            CandidateAnswer(
                id=2,
                attempt_id=attempt.id,
                exam_question_id=question.id,
                selected_option_id=option.id,
            ),
        ]
    )

    with pytest.raises(IntegrityError):
        db.flush()
