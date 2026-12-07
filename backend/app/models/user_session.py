"""Persistent opaque user login sessions.

Only the SHA-256 digest of a session token is stored; the raw token is returned
to the caller once and is never persisted. Sessions are associated with
``users`` and remain independent of candidate invitation tokens. HR and
Technical Support accounts use this table; its schema is not role-specific.
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base


class UserSession(Base):
    """A server-side bearer session associated with a row in ``users``."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        Index("ix_user_sessions_user_id", "user_id"),
        UniqueConstraint("token_digest", name="uq_user_sessions_token_digest"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Unique digest of the opaque bearer token. The raw token is never stored.
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", name="fk_user_sessions_user_id_users", ondelete="CASCADE"),
        nullable=False,
    )
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped["HRUser"] = relationship(back_populates="sessions")
