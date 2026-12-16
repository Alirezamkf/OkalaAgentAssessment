"""Shared staff user model and the information needed to identify the user.

This is the canonical account model for every staff role (HR, HRAdmin,
HRManagement, TechnicalSupport). It maps the shared ``users`` table and is not
specific to the human resources section; the class name reflects that.
"""

from typing import TYPE_CHECKING

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database.base import Base

if TYPE_CHECKING:
    from app.models.assessment_attempt import AssessmentAttempt
    from app.models.user_session import UserSession


class User(Base):
    """Staff account authorized to use the system, identified by its role.

    Inheritance from ``Base`` maps this model using the shared SQLAlchemy
    declarative convention and registers its table in ``Base.metadata``.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport')",
            name="ck_users_role_allowed",
        ),
        CheckConstraint(
            "NOT is_system_account OR "
            "(role IS NOT NULL AND role = 'HRManagement')",
            name="ck_users_system_account_role",
        ),
        Index(
            "uq_users_single_system_account",
            "is_system_account",
            unique=True,
            postgresql_where=text("is_system_account"),
            sqlite_where=text("is_system_account = 1"),
        ),
    )

    # Unique numeric identifier generated automatically for each user.
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    # The username must be required and unique so that every account is identifiable.
    username: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    # Only the hash is stored so the raw password is not kept in the database.
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    # Employee's given name.
    first_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Employee's family name.
    last_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Employee's job title or organizational position.
    position: Mapped[str] = mapped_column(String(150), nullable=False)
    # Optional account display label used by Technical Support identities.
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # System role is separate from the employee's job title in ``position``.
    # There is deliberately no default: account creation must choose a role.
    role: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # At most one durable system account is allowed; database triggers protect
    # its identity and role while still permitting profile/password changes.
    is_system_account: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # External path or identifier for the profile image; image bytes are not stored here.
    profile_image_reference: Mapped[str | None] = mapped_column(String(500), nullable=True)
    # SHA-256 digest of the permanent Telegram access key; never store the raw key.
    telegram_access_key_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)

    hr_decided_attempts: Mapped[list["AssessmentAttempt"]] = relationship(
        back_populates="hr_decided_by",
        foreign_keys="AssessmentAttempt.hr_decided_by_id",
    )
    sessions: Mapped[list["UserSession"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )
