"""Resolve HR roles directly from the ``users.role`` column."""

from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.hr_user import HRUser


class HRRoleResolutionError(Exception):
    """Base class for a role that cannot be authoritatively resolved."""


class HRRoleNotAssignedError(HRRoleResolutionError):
    """The HR account has no role value."""


class HRRoleInvalidError(HRRoleResolutionError):
    """The stored role is not a supported HR role."""


class HRUserNotFoundError(HRRoleResolutionError):
    """No HR account exists for the requested identifier."""


class HRManagementAssignmentError(HRRoleResolutionError):
    """HRManagement cannot be assigned through an application-level service."""


def resolve_hr_role(db: Session, hr_user_id: int) -> HRRole:
    """Return a valid HR role from ``users.role`` or fail closed."""

    hr_user = db.get(HRUser, hr_user_id)
    if hr_user is None:
        raise HRUserNotFoundError("HR account does not exist")
    if not isinstance(hr_user.role, str) or not hr_user.role.strip():
        raise HRRoleNotAssignedError("HR account has no role")
    try:
        return HRRole(hr_user.role.strip())
    except ValueError:
        # This also refuses TechnicalSupport and candidate in HR authorization.
        raise HRRoleInvalidError("HR account has an unsupported role value") from None


def resolve_hr_role_for_user(db: Session, hr_user: HRUser) -> HRRole:
    """Resolve the stored HR role for an already-loaded account."""

    return resolve_hr_role(db, hr_user.id)


def assign_hr_role(db: Session, hr_user_id: int, role: HRRole) -> HRUser:
    """Update ``users.role`` for an ordinary HR role, without committing."""

    if not isinstance(role, HRRole):
        raise HRRoleInvalidError("Role must be an approved HR role")
    if role is HRRole.HR_MANAGEMENT:
        raise HRManagementAssignmentError(
            "HRManagement can only be provisioned through the database/admin path"
        )
    hr_user = db.get(HRUser, hr_user_id)
    if hr_user is None:
        raise HRUserNotFoundError("HR account does not exist")
    hr_user.role = role.value
    db.flush()
    return hr_user
