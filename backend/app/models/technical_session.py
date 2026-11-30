"""Persistent opaque Technical Team login sessions (Issue #250).

The mechanism mirrors Issue #82 exactly: only the SHA-256 digest of the opaque
bearer token is stored. Technical sessions live in their own table so a token
issued for one identity kind can never resolve to the other.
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


class TechnicalSession(Base):
    """A server-side session issued after Technical Team authentication."""

    __tablename__ = "technical_sessions"
    __table_args__ = (
        Index("ix_technical_sessions_technical_user_id", "technical_user_id"),
        UniqueConstraint(
            "token_digest", name="uq_technical_sessions_token_digest"
        ),
        ForeignKeyConstraint(
            ["technical_user_id"],
            ["technical_users.id"],
            name="fk_technical_sessions_technical_user_id_technical_users",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    technical_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
