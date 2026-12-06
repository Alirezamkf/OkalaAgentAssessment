"""Shared staff login endpoint for HR and Technical Support (Issue #83)."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.schemas.staff_auth import StaffAuthenticationResponse, StaffLoginRequest
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.staff_login import authenticate_staff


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
    """Authenticate a local staff login for either staff identity type.

    Identity and role are resolved by the backend from persisted account data.
    Invalid credentials, unknown accounts, and context/identity mismatches all
    return the same generic 401 without revealing account existence or type.
    """

    try:
        return authenticate_staff(db, request)
    except HRAuthenticationError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication credentials",
            headers={"WWW-Authenticate": "Bearer"},
        ) from None
