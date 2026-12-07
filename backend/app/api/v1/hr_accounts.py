"""HR management endpoints for account creation and HRAdmin changes (Issue #245).

All routes require an authenticated HR actor with the persisted role required by
the approved matrix. Handlers stay thin: authorization and state changes live in
the service layer, and the API translates domain errors into fixed responses
without exposing database details.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.dependencies.hr_management_auth import get_hr_management_actor
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.schemas.hr_account_management import (
    HRAdminChangeRequest,
    HRAdminChangeResponse,
    HRAccountCreateRequest,
    HRAccountCreatedResponse,
)
from app.services.hr_account_management import (
    HRAuthorizationError,
    HRManagementOperationError,
    HRUsernameConflictError,
    HRTargetNotFoundError,
    create_hr_account,
    grant_hr_admin,
    revoke_hr_admin,
    require_hr_management_role,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-management"])


def _forbidden() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


def _conflict() -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Conflict")


@router.post(
    "/accounts",
    response_model=HRAccountCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_account(
    request: HRAccountCreateRequest,
    actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
) -> HRAccountCreatedResponse:
    """Create one ordinary HR account (HRAdmin or HRManagement actor)."""

    try:
        user = create_hr_account(
            db,
            actor,
            username=request.username,
            password=request.password.get_secret_value(),
            first_name=request.first_name,
            last_name=request.last_name,
            position=request.position,
            role=request.role,
        )
        db.commit()
    except HRAuthorizationError:
        db.rollback()
        raise _forbidden() from None
    except (HRManagementOperationError, ValueError):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid HR account request",
        ) from None
    except (HRUsernameConflictError, IntegrityError):
        db.rollback()
        raise _conflict() from None

    return HRAccountCreatedResponse(
        id=user.id, username=user.username, role=request.role
    )


@router.post(
    "/accounts/{target_hr_user_id}/grant-hr-admin",
    response_model=HRAdminChangeResponse,
)
def grant_admin(
    target_hr_user_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> HRAdminChangeResponse:
    """Grant HRAdmin to an HR account. HRManagement actor only."""

    try:
        require_hr_management_role(actor)
        assignment = grant_hr_admin(db, actor, target_hr_user_id)
        db.commit()
    except HRAuthorizationError:
        db.rollback()
        raise _forbidden() from None
    except (HRManagementOperationError, ValueError):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid HRAdmin grant request",
        ) from None
    except HRTargetNotFoundError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="HR account not found"
        ) from None
    except IntegrityError:
        db.rollback()
        raise _conflict() from None

    return HRAdminChangeResponse(
        target_hr_user_id=target_hr_user_id,
        role=assignment.role,
        status="hr_admin_granted",
    )


@router.post(
    "/accounts/{target_hr_user_id}/revoke-hr-admin",
    response_model=HRAdminChangeResponse,
)
def revoke_admin(
    target_hr_user_id: int,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> HRAdminChangeResponse:
    """Revoke HRAdmin from an HR account. HRManagement actor only."""

    try:
        require_hr_management_role(actor)
        assignment = revoke_hr_admin(db, actor, target_hr_user_id)
        db.commit()
    except HRAuthorizationError:
        db.rollback()
        raise _forbidden() from None
    except (HRManagementOperationError, ValueError):
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid HRAdmin revoke request",
        ) from None
    except HRTargetNotFoundError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="HR account not found"
        ) from None
    except IntegrityError:
        db.rollback()
        raise _conflict() from None

    return HRAdminChangeResponse(
        target_hr_user_id=target_hr_user_id,
        role=assignment.role,
        status="hr_admin_revoked",
    )
