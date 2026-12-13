"""Hashes of browser sessions permanently displaced from an attempt."""
from sqlalchemy import BigInteger, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.database.base import Base


class AttemptSessionRevocation(Base):
    __tablename__ = "attempt_session_revocations"
    __table_args__ = (UniqueConstraint("attempt_id", "session_id_hash", name="uq_attempt_session_revocation"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    attempt_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("assessment_attempts.id", ondelete="CASCADE"), nullable=False, index=True)
    session_id_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    generation: Mapped[int] = mapped_column(Integer, nullable=False)
