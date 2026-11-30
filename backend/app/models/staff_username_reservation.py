"""Global staff username reservation for HR and Technical Support (Issue #245).

One row claims a normalized username across both local staff account stores. The
unique constraint on ``normalized_username`` is the database-enforced boundary:
two concurrent provisioning requests cannot both claim the same username even
though the accounts live in separate tables.

The reservation and the account row are created in the same transaction by the
caller. A failed insert rolls back with the reservation, so no orphan remains.
"""

from sqlalchemy import BigInteger, CheckConstraint, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class StaffUsernameReservation(Base):
    """A single global claim on a staff username."""

    __tablename__ = "staff_username_reservations"
    __table_args__ = (
        UniqueConstraint(
            "normalized_username", name="uq_staff_username_reservations_normalized"
        ),
        CheckConstraint(
            "owner IN ('HR', 'TECHNICAL_SUPPORT')",
            name="ck_staff_username_reservations_owner",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(100), nullable=False)
    normalized_username: Mapped[str] = mapped_column(String(100), nullable=False)
    owner: Mapped[str] = mapped_column(String(20), nullable=False)
    hr_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    technical_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
