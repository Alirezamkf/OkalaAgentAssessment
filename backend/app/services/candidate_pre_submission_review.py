"""Read-only candidate pre-submission summary for one assessment attempt.

The persisted attempt question order is the complete snapshot for this read.
Answers are counted only when they belong to the same attempt, reference a
question in that order, and have a non-NULL selected option. No question or
answer content is loaded or returned.

The caller owns the transaction. This service performs reads only and does not
flush, commit, roll back, or otherwise mutate the attempt or its answers.
"""

from dataclasses import dataclass

from sqlalchemy import and_, distinct, func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer

__all__ = [
    "AttemptNotFoundError",
    "AttemptNotInProgressError",
    "CandidatePreSubmissionReview",
    "CandidatePreSubmissionReviewError",
    "get_candidate_pre_submission_review",
]


class CandidatePreSubmissionReviewError(Exception):
    """Base class for pre-submission review domain errors."""


class AttemptNotFoundError(CandidatePreSubmissionReviewError):
    """No assessment attempt has the requested internal identifier."""


class AttemptNotInProgressError(CandidatePreSubmissionReviewError):
    """Pre-submission review is available only while an attempt is active."""


@dataclass(frozen=True)
class CandidatePreSubmissionReview:
    """The only values exposed by the internal pre-submission summary."""

    total_questions: int
    answered_questions: int
    unanswered_questions: int


def get_candidate_pre_submission_review(
    db: Session,
    attempt_id: int,
    invitation_id: int,
) -> CandidatePreSubmissionReview:
    """Return answer counts for an existing ``In Progress`` attempt.

    The attempt must belong to the invitation resolved from the bearer token.
    Total questions are the distinct snapshot questions persisted in this
    invitation's order. An answer counts only when the ordered question and
    answer share both the attempt id and question id, and the answer has a
    selected option. Missing, unvisited, and explicitly cleared answers are
    unanswered.
    """

    # Keep caller-pending changes untouched: ORM queries normally autoflush.
    # Read only lifecycle state so score and HR-decision fields are never loaded.
    with db.no_autoflush:
        attempt = db.execute(
            select(
                AssessmentAttempt.status,
                AssessmentAttempt.exam_invitation_id,
            ).where(
                AssessmentAttempt.id == attempt_id
            )
        ).one_or_none()
        if attempt is None:
            raise AttemptNotFoundError("Assessment attempt does not exist")
        attempt_status, attempt_invitation_id = attempt
        if attempt_invitation_id != invitation_id:
            raise AttemptNotFoundError("Assessment attempt does not belong to invitation")
        if attempt_status is not AttemptStatus.IN_PROGRESS:
            raise AttemptNotInProgressError("Assessment attempt is not In Progress")

        total_questions = db.scalar(
            select(func.count(distinct(AttemptQuestionOrder.exam_question_id))).where(
                AttemptQuestionOrder.attempt_id == attempt_id,
                AttemptQuestionOrder.exam_invitation_id == invitation_id,
            )
        )
        answered_questions = db.scalar(
            select(func.count(distinct(AttemptQuestionOrder.exam_question_id)))
            .select_from(AttemptQuestionOrder)
            .join(
                CandidateAnswer,
                and_(
                    CandidateAnswer.attempt_id == AttemptQuestionOrder.attempt_id,
                    CandidateAnswer.exam_question_id
                    == AttemptQuestionOrder.exam_question_id,
                ),
            )
            .where(
                AttemptQuestionOrder.attempt_id == attempt_id,
                AttemptQuestionOrder.exam_invitation_id == invitation_id,
                CandidateAnswer.attempt_id == attempt_id,
                CandidateAnswer.selected_option_id.is_not(None),
            )
        )

    total = int(total_questions or 0)
    answered = int(answered_questions or 0)
    return CandidatePreSubmissionReview(
        total_questions=total,
        answered_questions=answered,
        unanswered_questions=total - answered,
    )
