"""Locally provisioned Technical Team accounts (Issue #250).

Technical Team identities are deliberately separate from HR accounts: they live
in their own table, are never added to the HR role set, and carry no HR role.
Only a password hash is stored. Accounts are created by an administrative
provisioning service, never by a public registration endpoint.
"""

from sqlalchemy import BigInteger, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class TechnicalUser(Base):
    """A locally provisioned Technical Team account."""

    __tablename__ = "technical_users"
    __table_args__ = (
        UniqueConstraint("username", name="uq_technical_users_username"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # Unique and non-null so an account is always identifiable. Collision with
    # an HR username is rejected by the provisioning service and by login.
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    display_name: Mapped[str] = mapped_column(String(255), nullable=False)
    profile_image_reference: Mapped[str | None] = mapped_column(
        String(500), nullable=True
    )
