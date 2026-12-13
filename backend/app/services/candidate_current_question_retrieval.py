"""Issue #124: candidate current question retrieval service.

This module owns one read: given an attempt and a one-based requested position,
return exactly one question from that invitation's immutable snapshot, as the
candidate-facing schema, with its options in the stored order.

What this service does
----------------------
* It resolves the attempt, its invitation, and its exam, and refuses the
  request when those rows do not describe one another.
* It requires the attempt to be ``In Progress``. A ``Not Started`` attempt has
  not begun, so the candidate has no question to be shown; every other terminal
  or interrupted state has ended the attempt's delivery, so nothing may be
  returned from it. The service never changes status to make a request valid.
* It reads the question through ``AttemptQuestionOrder`` and nothing else. The
  persisted order row for the requested position is the authority for which
  question is at that position. No template table, no bank table, and no
  ``ExamTemplateQuestion*`` reference appears anywhere in this module: the
  candidate's content is the invitation's own snapshot.
* It never chooses, shuffles, or reorders anything. Ordering was decided once
  by Issue #123 and is read here, not re-derived. Options are returned in
  ascending stored ``position``, which is the order they were authored in;
  the service does not randomize them.
* It is read-only. It takes no lock, writes nothing, flushes nothing, and
  contains no ``commit()``, ``rollback()``, or ``begin()``. The caller owns
  the transaction.

The candidate-facing contract
-----------------------------
The result is a ``CandidateQuestion``, which carries no score, no correctness
flag, no answer key, and no template or HR metadata. The mapping from ORM row
to schema is an explicit allowlist rather than ``model_validate`` on the ORM
object, for two reasons. The ORM column is named ``text`` where the schema
field is ``question_text``, so ``from_attributes`` cannot map it anyway. And
an allowlist cannot leak a field that a future ORM change adds: a direct
``model_validate`` would silently start returning ``score`` or ``is_correct``
the moment either became a schema field. The allowlist is what makes that
impossible by construction, not by discipline. The only persisted answer data
included is the current attempt's selected option id for the question being
returned, so a candidate can restore their own in-progress selection.

Read-only, therefore unlocked
-----------------------------
This service takes no row lock, and that is deliberate. Issue #123's lock
order (``exam -> invitation -> attempt``) exists because that service writes:
the attempt lock is what serializes generation. This service writes nothing,
so there is no invariant to protect from another writer, and a lock here
would only serialize readers against each other for no gain. Consistency of
the returned question comes from the rows being immutable: the snapshot is
created for the invitation, and the order rows do not change after
Issue #123 persists them.
"""

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer
from app.models.exam import Exam
from app.models.exam_invitation import ExamInvitation
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.schemas.candidate_question import CandidateQuestion, CandidateQuestionOption

logger = logging.getLogger(__name__)

__all__ = [
    "AttemptNotInProgressError",
    "AttemptNotFoundError",
    "CandidateQuestionRetrievalError",
    "InvalidPositionError",
    "MissingQuestionOrderError",
    "InconsistentAttemptRelationshipError",
    "InconsistentQuestionSnapshotError",
    "get_candidate_current_question",
]


class CandidateQuestionRetrievalError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AttemptNotFoundError(CandidateQuestionRetrievalError):
    """No assessment attempt has the requested id."""


class AttemptNotInProgressError(CandidateQuestionRetrievalError):
    """The attempt is not ``In Progress``, so no question may be delivered.

    This is a lifecycle refusal, not a data error: the caller asked for a
    question from an attempt that has not started or has already ended. The
    service does not transition the attempt, does not activate it, and does not
    treat the request as license to change any state.
    """


class InvalidPositionError(CandidateQuestionRetrievalError):
    """The requested position is not a positive one-based position.

    Positions are one-based because Issue #123 persists them that way, so 0 and
    every negative value name no question. This is refused at the boundary
    rather than resolved against the stored order, because a non-positive
    position is a caller mistake, not a lookup miss.
    """


class MissingQuestionOrderError(CandidateQuestionRetrievalError):
    """No persisted order row exists at the requested position.

    The persisted order is complete by construction: every selected question
    is assigned exactly one position from ``1..n``. A position with no row is
    therefore an incomplete or corrupt order, and the service refuses it rather
    than guessing a nearby question.
    """


class InconsistentAttemptRelationshipError(CandidateQuestionRetrievalError):
    """The attempt, its invitation, and its exam do not describe one another.

    A corrupt row rather than a candidate mistake. It fails closed instead of
    guessing which record is authoritative, matching the convention Issue
    #120 and Issue #123 use for a mismatched attempt identity.
    """


class InconsistentQuestionSnapshotError(CandidateQuestionRetrievalError):
    """The order or answer points outside this invitation's snapshot.

    The composite foreign keys normally bind an order row to the invitation's own
    question rows, so under a correctly migrated schema this cannot happen. It
    fails closed anyway: content that does not belong to the attempt's invitation is
    not content this service may show a candidate.
    """


def _read_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Load the attempt and refuse the request if its status is not running.

    The status is checked before anything else is read. A request for a
    ``Not Started`` or ended attempt is refused without touching the order,
    the snapshot, or the options, because there is nothing to deliver.
    """

    attempt = db.get(AssessmentAttempt, attempt_id)
    if attempt is None:
        raise AttemptNotFoundError(f"Assessment attempt {attempt_id} does not exist")

    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise AttemptNotInProgressError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; "
            "a question may only be retrieved while an attempt is In Progress"
        )

    return attempt


def _assert_consistent(
    *,
    attempt: AssessmentAttempt,
    invitation: ExamInvitation | None,
    exam: Exam | None,
) -> None:
    """The three rows must describe one attempt, or the request fails closed.

    Nothing here is inferred from one row to another: if the invitation or the
    exam is missing, or any link disagrees, the service refuses rather than
    deciding which record to trust.
    """

    if invitation is None:
        raise InconsistentAttemptRelationshipError(
            f"Exam invitation {attempt.exam_invitation_id} referenced by attempt "
            f"{attempt.id} does not exist"
        )
    if exam is None:
        raise InconsistentAttemptRelationshipError(
            f"Exam {attempt.exam_id} referenced by attempt {attempt.id} does not exist"
        )
    if invitation.exam_id != exam.id:
        raise InconsistentAttemptRelationshipError(
            f"Invitation {invitation.id} does not belong to exam {exam.id}"
        )
    if attempt.exam_invitation_id != invitation.id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} does not belong to invitation {invitation.id}"
        )
    if attempt.exam_id != exam.id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} does not belong to exam {exam.id}"
        )
    if attempt.candidate_id != invitation.candidate_id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} and invitation {invitation.id} name different candidates"
        )


def _read_order_position(db: Session, attempt_id: int, position: int) -> int:
    """The question id the persisted order assigns to this position.

    ``AttemptQuestionOrder`` is read with a composite equality on attempt and
    position, so the row is the attempt's own and no other attempt's order can
    be reached through this call.
    """

    row = db.execute(
        select(AttemptQuestionOrder.exam_question_id)
        .where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.position == position,
        )
    ).one_or_none()

    if row is None:
        raise MissingQuestionOrderError(
            f"Attempt {attempt_id} has no persisted question order at position {position}"
        )

    return row.exam_question_id


def _read_question(
    db: Session,
    invitation_id: int,
    exam_question_id: int,
) -> ExamQuestion:
    """The invitation's own snapshot row for this question id, or a refusal.

    Invitation scoping is part of the query: a question belonging to another
    invitation is indistinguishable from a missing row here, which is the
    fail-closed outcome.
    """

    question = db.scalars(
        select(ExamQuestion).where(
            ExamQuestion.id == exam_question_id,
            ExamQuestion.exam_invitation_id == invitation_id,
        )
    ).one_or_none()

    if question is None:
        raise InconsistentQuestionSnapshotError(
            f"Question {exam_question_id} is not a snapshot of invitation {invitation_id}"
        )

    return question


def _read_options(
    db: Session,
    invitation_id: int,
    exam_question_id: int,
) -> list[ExamQuestionOption]:
    """The question's options in ascending stored position.

    Ascending stored position is the authored order and the only order read
    here. No shuffle, no re-sorting by id or text, and no selection: the
    candidate sees the options as they were stored.
    """

    return list(
        db.scalars(
            select(ExamQuestionOption)
            .where(ExamQuestionOption.exam_question_id == exam_question_id)
            .where(ExamQuestionOption.exam_invitation_id == invitation_id)
            .order_by(ExamQuestionOption.position)
        ).all()
    )


def _read_selected_option_id(
    db: Session,
    *,
    attempt_id: int,
    invitation_id: int,
    exam_question_id: int,
) -> int | None:
    """Restore only the saved selection for this attempt's current snapshot question."""

    answer = db.scalars(
        select(CandidateAnswer).where(
            CandidateAnswer.attempt_id == attempt_id,
            CandidateAnswer.exam_question_id == exam_question_id,
        )
    ).one_or_none()
    if answer is None or answer.selected_option_id is None:
        return None

    option_exists = db.scalar(
        select(ExamQuestionOption.id).where(
            ExamQuestionOption.id == answer.selected_option_id,
            ExamQuestionOption.exam_question_id == exam_question_id,
            ExamQuestionOption.exam_invitation_id == invitation_id,
        )
    )
    if option_exists is None:
        raise InconsistentQuestionSnapshotError(
            f"Saved option {answer.selected_option_id} is not part of "
            f"question {exam_question_id} in invitation {invitation_id}"
        )

    return answer.selected_option_id


def _to_candidate_option(option: ExamQuestionOption) -> CandidateQuestionOption:
    """Map one ORM option onto the candidate contract, field by field.

    Explicit, and nothing else: ``id``, ``option_text`` from ``text``, and
    ``position``. ``is_correct`` is never read, so it cannot be returned.
    """

    return CandidateQuestionOption(
        id=option.id,
        option_text=option.text,
        position=option.position,
    )


def _to_candidate_question(
    question: ExamQuestion,
    position: int,
    options: list[ExamQuestionOption],
    selected_option_id: int | None,
) -> CandidateQuestion:
    """Map the ORM snapshot onto the candidate contract through an allowlist.

    ``position`` comes from the persisted order row, not from the question, and
    ``question_text`` comes from ``ExamQuestion.text``: the two names differ,
    which is exactly why ``model_validate`` on the ORM object is not used.
    ``score`` and ``exam_id`` are deliberately absent.
    """

    return CandidateQuestion(
        id=question.id,
        question_text=question.text,
        image_reference=question.image_reference,
        position=position,
        selected_option_id=selected_option_id,
        options=[_to_candidate_option(option) for option in options],
    )


def get_candidate_current_question(
    db: Session,
    attempt_id: int,
    position: int,
) -> CandidateQuestion:
    """Return the candidate-facing question stored at one position of an attempt.

    The caller owns the transaction. This function is read-only: it takes no
    lock, writes nothing, flushes nothing, and has no ``commit()``, no
    ``rollback()``, and no ``begin()``. It mutates no ORM entity, so a repeated
    call returns the same snapshot content every time.

    Args:
        db: Caller-owned session. Used for reads only.
        attempt_id: The attempt to read. It is the only attempt identifier
            accepted; the invitation, exam, and questions are resolved from it.
        position: The requested one-based position within the attempt's
            persisted question order. Positive integers only.

    Returns:
        A ``CandidateQuestion`` carrying the question text, its optional image
        reference, the requested position, the attempt's saved option id for
        that question (if any), and its options in ascending stored position.
        No score, no correctness flag, no answer key, no template or HR metadata.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        AttemptNotInProgressError: The attempt is not ``In Progress``.
        InvalidPositionError: The requested position is not a positive integer.
        InconsistentAttemptRelationshipError: The attempt, invitation, and exam
            do not describe one another.
        MissingQuestionOrderError: No persisted order row exists at that
            position.
        InconsistentQuestionSnapshotError: The order row does not name a
            question of the attempt's exam.
    """

    if not isinstance(position, int) or isinstance(position, bool) or position < 1:
        raise InvalidPositionError(
            f"Question position must be a positive one-based integer; got {position!r}"
        )

    # Step 1: the attempt, and its lifecycle gate. Nothing is read from the
    # snapshot until the attempt is known to be delivering.
    attempt = _read_attempt(db, attempt_id)

    # Step 2: the invitation and the exam, resolved from the attempt alone.
    invitation = db.get(ExamInvitation, attempt.exam_invitation_id)
    exam = db.get(Exam, attempt.exam_id)

    # Step 3: the three rows must describe one attempt. Fail closed.
    _assert_consistent(attempt=attempt, invitation=invitation, exam=exam)

    # Step 4: the persisted order is the authority for what sits at this
    # position. Nothing is chosen, shuffled, or re-derived here.
    exam_question_id = _read_order_position(db, attempt.id, position)

    # Step 5: the immutable snapshot owned by this invitation.
    question = _read_question(db, invitation.id, exam_question_id)

    # Step 6: the options in ascending stored position, never randomized.
    options = _read_options(db, invitation.id, question.id)

    # Step 7: restore only this attempt's saved selection for the current
    # question, then map both through the candidate-facing allowlist.
    selected_option_id = _read_selected_option_id(
        db,
        attempt_id=attempt.id,
        invitation_id=invitation.id,
        exam_question_id=question.id,
    )
    result = _to_candidate_question(
        question,
        position,
        options,
        selected_option_id,
    )

    logger.info(
        "candidate_question_retrieved attempt_id=%s exam_id=%s position=%s question_id=%s",
        attempt.id,
        exam.id,
        position,
        question.id,
    )
    return result