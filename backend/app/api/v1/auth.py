"""Shared staff login endpoint for HR and Technical Support (Issue #83)."""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.staff_auth import (
    StaffAuthenticationResponse,
    StaffLoginRequest,
    StaffPasswordChangeRequest,
)
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.staff_password import (
    StaffPasswordChangeError,
    change_staff_password,
)
from app.services.staff_login import authenticate_staff
from app.services.operational_events import record_operational_event
from app.services.user_session import AuthenticatedHR


router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post(
    "/staff-login",
    response_model=StaffAuthenticationResponse,
    status_code=status.HTTP_200_OK,
)
def staff_login(
    request: StaffLoginRequest,
    db: Session = Depends(get_db),
) -> StaffAuthenticationResponse:
    """Authenticate staff using credentials and the persisted role.

    Identity and role are resolved by the backend from persisted account data.
    Invalid credentials, unknown accounts, and unsupported roles all return
    the same generic 401 without revealing account existence or type.
    """

    try:
        response = authenticate_staff(db, request)
        db.commit()
        return response
    except HRAuthenticationError:
        db.rollback()
        # A staff login failure is operationally relevant (a locked-out or
        # misconfigured account looks like this), but the submitted username,
        # password, and any token are never recorded: only the fixed reason.
        record_operational_event(
            category="authentication_failure",
            severity="warning",
            service="backend",
            message="Staff login failed: invalid_credentials",
            http_status=status.HTTP_401_UNAUTHORIZED,
            error_type="invalid_credentials",
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
)
def change_password(
    request: StaffPasswordChangeRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Change the authenticated user's password after re-verifying it."""

    try:
        change_staff_password(
            db,
            actor,
            current_password=request.current_password.get_secret_value(),
            new_password=request.new_password.get_secret_value(),
        )
        db.commit()
    except StaffPasswordChangeError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Unable to change password",
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)
