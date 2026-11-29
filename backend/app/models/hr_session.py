"""Persistent opaque HR login sessions (Issue #82).

Only the SHA-256 digest of a session token is stored; the raw token is returned
to the caller once and is never persisted. Sessions are independent of the
seven-column ``hr_users`` table and of candidate invitation tokens.
"""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class HRSession(Base):
    """A server-side session issued after successful HR authentication."""

    __tablename__ = "hr_sessions"
    __table_args__ = (
        Index("ix_hr_sessions_hr_user_id", "hr_user_id"),
        UniqueConstraint(
            "token_digest", name="uq_hr_sessions_token_digest"
        ),
        ForeignKeyConstraint(
            ["hr_user_id"],
            ["hr_users.id"],
            name="fk_hr_sessions_hr_user_id_hr_users",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Unique digest of the opaque bearer token. The raw token is never stored.
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    hr_user_id: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
