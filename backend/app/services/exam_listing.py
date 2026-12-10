"""Read-only HR exam listing (Issue #208)."""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.exam import Exam, ExamStatus

__all__ = ["ExamListingItem", "list_hr_exams"]


@dataclass(frozen=True)
class ExamListingItem:
    """The existing exam fields permitted in an HR listing row."""

    id: int
    name: str
    status: ExamStatus
    duration_minutes: int
    available_from: datetime
    available_until: datetime


def list_hr_exams(db: Session) -> list[ExamListingItem]:
    """Return all exams in stable id order using an explicit field allowlist.

    The query never materializes the ORM entity or follows its relationships, so
    candidate, invitation, question, answer-key, and other assessment data are
    outside this service's result. The authenticated HR API/workflow caller owns
    authorization, and the caller owns the database transaction.
    """

    statement = (
        select(
            Exam.id,
            Exam.name,
            Exam.status,
            Exam.duration_minutes,
            Exam.available_from,
            Exam.available_until,
        )
        .order_by(Exam.id.asc())
    )

    with db.no_autoflush:
        rows = db.execute(statement).all()

    return [
        ExamListingItem(
            id=row.id,
            name=row.name,
            status=row.status,
            duration_minutes=row.duration_minutes,
            available_from=row.available_from,
            available_until=row.available_until,
        )
        for row in rows
    ]
