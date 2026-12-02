"""ORM model for positive recording consent recorded by an invitation."""

from datetime import datetime, timezone
from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.exam_invitation import ExamInvitation


class CandidateConsent(Base):
    """Positive consent acceptance for exactly one exam invitation."""

    __tablename__ = "candidate_consents"
    __table_args__ = (
        UniqueConstraint(
            "exam_invitation_id",
            name="uq_candidate_consents_exam_invitation_id",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    exam_invitation_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("exam_invitations.id"),
        nullable=False,
    )
    # A consent row's existence means acceptance; no consent wording is stored.
    accepted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    # Issue #97 / FR-15: the version of the consent text the candidate accepted.
    #
    # FR-15 (page 7) requires acceptance to be stored with its time *and* the
    # version of the text that was shown, so that a later change to the wording
    # cannot retroactively alter what this candidate agreed to. Only the version
    # identifier is stored, never the wording itself (DD-15, page 18, keeps the
    # text in the Frontend).
    #
    # The value is chosen by the backend from
    # ``app.services.candidate_consent.CONSENT_TEXT_VERSION`` and is never taken
    # from a request, so a client cannot claim to have accepted a version it was
    # not shown.
    #
    # Non-nullable and with no default: every consent row must state which text
    # it accepted. The additive migration backfills pre-existing rows with the
    # initial version, which is the only version that can have been displayed
    # before this column existed, and then enforces NOT NULL. There is no server
    # default, so a future insert cannot silently inherit a stale version: the
    # service always supplies the current constant explicitly.
    consent_text_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )

    exam_invitation: Mapped["ExamInvitation"] = relationship(
        back_populates="consent",
    )
