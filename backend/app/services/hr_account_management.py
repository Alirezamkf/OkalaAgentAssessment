"""HR account creation and HRAdmin grant/revoke (Issue #245).

Authorization is decided only from the authenticated identity and its persisted
role, never from the request. The approved matrix is:

* ``HR`` has the same assessment permissions as the other two roles but no HR
  management access at all.
* ``HRAdmin`` and ``HRManagement`` may create ordinary HR accounts.
* Only ``HRManagement`` may grant or revoke ``HRAdmin``.
* No application path creates, assigns, or revokes ``HRManagement``.

Every write goes through ``assign_hr_role`` so the one-authoritative-role model
and the HRManagement exclusion stay in a single place. The caller owns the
transaction boundary at the API layer; each function here flushes and leaves the
commit to its caller so account creation and role assignment stay atomic.
"""

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.password import hash_password
from app.domain.hr_roles import HRRole
from app.models.hr_user import HRUser
from app.services.hr_role_resolution import (
    HRManagementAssignmentError,
    HRRoleResolutionError,
    assign_hr_role,
    resolve_hr_role_for_user,
)
from app.services.user_session import AuthenticatedHR
from app.storage.question_image_service import QuestionImageService
from app.storage.question_image_interface import QuestionImageReadError
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    TechnicalUsernameTakenError,
    provision_technical_user,
)

logger = logging.getLogger(__name__)


class HRAuthorizationError(Exception):
    """The authenticated identity is not permitted to perform this operation."""


class HRManagementOperationError(Exception):
    """The requested HR management operation is not allowed by the role rules."""


class HRTargetNotFoundError(Exception):
    """No HR account exists for the requested target identifier."""


class HRUsernameConflictError(Exception):
    """The requested username is already claimed by a staff account."""


# Roles an actor may hand out when creating an account. HRManagement is absent by
# design: it is provisioned only through the database/administrative path.
_CREATABLE_ROLES = {
    HRRole.HR_MANAGEMENT: (HRRole.HR, HRRole.HR_ADMIN),
    HRRole.HR_ADMIN: (HRRole.HR,),
}


def _actor_role(actor: AuthenticatedHR) -> HRRole:
    """Return the actor's persisted role, failing closed on anything unusable."""

    role = getattr(actor, "role", None)
    if not isinstance(role, HRRole):
        raise HRAuthorizationError("authenticated role is not usable")
    return role


def require_hr_management_access(actor: AuthenticatedHR) -> HRRole:
    """Require HRAdmin or HRManagement; ordinary HR is refused."""

    role = _actor_role(actor)
    if role not in (HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT):
        raise HRAuthorizationError("HR management access is not permitted")
    return role


def require_hr_management_role(actor: AuthenticatedHR) -> HRRole:
    """Require HRManagement exactly; HRAdmin is explicitly refused."""

    role = _actor_role(actor)
    if role is not HRRole.HR_MANAGEMENT:
        raise HRAuthorizationError("only HRManagement may perform this operation")
    return role


def create_hr_account(
    db: Session,
    actor: AuthenticatedHR,
    *,
    username: str,
    password: str,
    first_name: str,
    last_name: str,
    position: str,
    role: HRRole = HRRole.HR,
    profile_image_reference: str | None = None,
    profile_image_service: QuestionImageService | None = None,
) -> HRUser:
    """Create one ordinary HR account with its authoritative role.

    ``role`` must be an ``HRRole`` member; client-supplied strings are rejected.
    An ``HRAdmin`` actor may create only ``HR`` accounts, because creating an
    ``HRAdmin`` account is itself an HRAdmin grant. ``HRManagement`` may create
    ``HR`` or ``HRAdmin``. Nothing here can create ``HRManagement``.

    The users table's unique username constraint is authoritative, so a
    concurrent account creation cannot claim the same username twice.
    """

    actor_role = require_hr_management_access(actor)

    if not isinstance(role, HRRole):
        raise HRManagementOperationError("role must be an approved HR role")
    if role is HRRole.HR_MANAGEMENT:
        raise HRManagementOperationError(
            "HRManagement cannot be created through the application"
        )
    if role not in _CREATABLE_ROLES[actor_role]:
        raise HRAuthorizationError(
            "this role cannot be granted by the authenticated role"
        )
    _validate_profile_image_reference(
        profile_image_reference, profile_image_service
    )

    username = username.strip()
    if not username:
        raise HRManagementOperationError("username must not be blank")

    existing = db.scalar(select(HRUser.id).where(HRUser.username == username))
    if existing is not None:
        raise HRUsernameConflictError("username is already in use")

    user = HRUser(
        username=username,
        password_hash=hash_password(password),
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        position=position.strip(),
        role=role.value,
        profile_image_reference=profile_image_reference,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HRUsernameConflictError("username is already in use") from exc

    logger.info(
        "hr_account_created actor_hr_user_id=%s created_hr_user_id=%s role=%s",
        actor.hr_user.id,
        user.id,
        role.value,
    )
    return user


def create_technical_support_account(
    db: Session,
    actor: AuthenticatedHR,
    *,
    username: str,
    password: str,
    first_name: str,
    last_name: str,
    position: str,
    profile_image_reference: str | None = None,
    profile_image_service: QuestionImageService | None = None,
) -> HRUser:
    """Create one TechnicalSupport user row for an authorized HR manager."""

    require_hr_management_access(actor)
    if not username.strip() or not first_name.strip() or not last_name.strip():
        raise HRManagementOperationError("Required account fields must not be blank")
    if not position.strip() or not password:
        raise HRManagementOperationError("Required account fields must not be blank")
    _validate_profile_image_reference(
        profile_image_reference, profile_image_service
    )
    try:
        return provision_technical_user(
            db,
            username=username,
            password=password,
            first_name=first_name,
            last_name=last_name,
            position=position,
            profile_image_reference=profile_image_reference,
        )
    except (TechnicalUsernameConflictError, TechnicalUsernameTakenError):
        raise HRUsernameConflictError("username is already in use") from None


def _validate_profile_image_reference(
    reference: str | None,
    service: QuestionImageService | None,
) -> None:
    """Accept only image references that exist in the configured image store."""

    if reference is None:
        return
    if service is None:
        raise HRManagementOperationError("Profile image storage is unavailable")
    try:
        service.retrieve(reference)
    except (QuestionImageReadError, ValueError):
        raise HRManagementOperationError("Profile image reference is invalid") from None


def _load_target(db: Session, target_hr_user_id: int) -> tuple[HRUser, HRRole]:
    """Load the target account and its persisted role, or fail closed."""

    target = db.get(HRUser, target_hr_user_id)
    if target is None:
        raise HRTargetNotFoundError("HR account does not exist")
    try:
        current_role = resolve_hr_role_for_user(db, target)
    except (HRRoleResolutionError, LookupError, ValueError):
        raise HRTargetNotFoundError("HR account has no usable role") from None
    return target, current_role


def grant_hr_admin(
    db: Session,
    actor: AuthenticatedHR,
    target_hr_user_id: int,
) -> HRUser:
    """Grant HRAdmin to an existing HR account. HRManagement only.

    Repeating a grant for an account that already holds HRAdmin is a no-op that
    returns the existing assignment, so a retried request cannot corrupt state.
    """

    require_hr_management_role(actor)
    target, current_role = _load_target(db, target_hr_user_id)

    if current_role is HRRole.HR_MANAGEMENT:
        raise HRManagementOperationError(
            "HRManagement cannot be granted or revoked through the application"
        )

    if current_role is HRRole.HR_ADMIN:
        return target

    try:
        assignment = assign_hr_role(db, target.id, HRRole.HR_ADMIN)
    except HRManagementAssignmentError as exc:
        db.rollback()
        raise HRManagementOperationError(str(exc)) from exc

    logger.info(
        "hr_admin_granted actor_hr_user_id=%s target_hr_user_id=%s",
        actor.hr_user.id,
        target.id,
    )
    return assignment


def revoke_hr_admin(
    db: Session,
    actor: AuthenticatedHR,
    target_hr_user_id: int,
) -> HRUser:
    """Revoke HRAdmin, returning the account to ordinary HR. HRManagement only.

    Repeating a revoke for an account that is already ordinary HR is a no-op.
    HRManagement itself can never be revoked here: that role is not managed by
    the application.
    """

    require_hr_management_role(actor)
    target, current_role = _load_target(db, target_hr_user_id)

    if current_role is HRRole.HR_MANAGEMENT:
        raise HRManagementOperationError(
            "HRManagement cannot be granted or revoked through the application"
        )

    if current_role is HRRole.HR:
        return target

    try:
        assignment = assign_hr_role(db, target.id, HRRole.HR)
    except HRManagementAssignmentError as exc:
        db.rollback()
        raise HRManagementOperationError(str(exc)) from exc

    logger.info(
        "hr_admin_revoked actor_hr_user_id=%s target_hr_user_id=%s",
        actor.hr_user.id,
        target.id,
    )
    return assignment
