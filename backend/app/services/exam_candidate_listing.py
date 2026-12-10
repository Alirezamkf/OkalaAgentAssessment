"""Read candidate and attempt summaries for one exam's invitations.

This service is a read-only loader, following the reporting-service boundary:
the API/workflow caller must authenticate and authorize the HR actor before
calling it. It reads only candidate identity/contact fields and invitation and
attempt statuses. The query is scoped through ``ExamInvitation`` and never
loads ORM entities or restricted assessment content.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.candidate import Candidate
from app.models.exam_invitation import ExamInvitation, InvitationStatus


@dataclass(frozen=True)
class ExamCandidateSummary:
    """Permitted HR-facing candidate fields for one exam invitation."""

    first_name: str
    last_name: str
    email: str | None
    phone: str | None
    invitation_status: InvitationStatus
    attempt_status: AttemptStatus | None


def list_exam_candidates(db: Session, *, exam_id: int) -> list[ExamCandidateSummary]:
    """Return the deterministically ordered invitees and optional attempt state.

    The query projects an explicit allowlist of fields. Its exam predicate is on
    ``ExamInvitation`` so a globally shared candidate is returned only for the
    requested exam. An outer join retains invitations that do not yet have an
    assessment attempt. No ORM entities are materialized or mutated, and the
    caller owns the transaction.

    Authentication and authorization are the caller's responsibility, as with
    the existing HR reporting services.
    """

    rows = db.execute(
        select(
            Candidate.first_name,
            Candidate.last_name,
            Candidate.email,
            Candidate.phone,
            ExamInvitation.status,
            AssessmentAttempt.status,
        )
        .select_from(ExamInvitation)
        .join(Candidate, Candidate.id == ExamInvitation.candidate_id)
        .outerjoin(
            AssessmentAttempt,
            (AssessmentAttempt.exam_invitation_id == ExamInvitation.id)
            & (AssessmentAttempt.exam_id == ExamInvitation.exam_id)
            & (AssessmentAttempt.candidate_id == ExamInvitation.candidate_id),
        )
        .where(ExamInvitation.exam_id == exam_id)
        .order_by(
            Candidate.last_name,
            Candidate.first_name,
            ExamInvitation.created_at,
            ExamInvitation.id,
        )
    ).all()

    return [
        ExamCandidateSummary(
            first_name=first_name,
            last_name=last_name,
            email=email,
            phone=phone,
            invitation_status=InvitationStatus(invitation_status),
            attempt_status=(
                AttemptStatus(attempt_status) if attempt_status is not None else None
            ),
        )
        for (
            first_name,
            last_name,
            email,
            phone,
            invitation_status,
            attempt_status,
        ) in rows
    ]
