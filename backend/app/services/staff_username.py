"""Shared username reservation for HR and Technical Support provisioning.

Both account-creation paths claim a username through this service. The unique
constraint on ``staff_username_reservations.normalized_username`` is the final
authority: an application-level existence check alone has a race window, but a
concurrent second insert fails in the database and must be translated into a
controlled conflict.

The caller owns the transaction. A reservation is flushed, not committed, so it
becomes durable only with the account row it protects.
"""

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.staff_username_reservation import StaffUsernameReservation


class StaffUsernameConflictError(Exception):
    """The normalized username is already claimed by a staff account."""


def normalize_staff_username(username: str) -> str:
    """Return the comparison form used by the global reservation table."""

    return username.strip().casefold()


def reserve_staff_username(
    db: Session,
    *,
    username: str,
    owner: str,
    hr_user_id: int | None = None,
    technical_user_id: int | None = None,
) -> StaffUsernameReservation:
    """Claim a username for one account in the current transaction.

    ``owner`` is backend-controlled: only the two approved staff identity owners
    are accepted. A duplicate or concurrent claim raises
    ``StaffUsernameConflictError`` without exposing database details.
    """

    if owner not in ("HR", "TECHNICAL_SUPPORT"):
        raise ValueError("unsupported staff username owner")
    normalized = normalize_staff_username(username)
    if not normalized:
        raise ValueError("username must not be blank")

    reservation = StaffUsernameReservation(
        username=username.strip(),
        normalized_username=normalized,
        owner=owner,
        hr_user_id=hr_user_id,
        technical_user_id=technical_user_id,
    )
    db.add(reservation)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise StaffUsernameConflictError("username is already in use") from exc
    return reservation
