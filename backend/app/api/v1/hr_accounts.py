"""HR management endpoints for account creation and HRAdmin changes (Issue #245).

All routes require an authenticated HR actor with the persisted role required by
the approved matrix. Handlers stay thin: authorization and state changes live in
the service layer, and the API translates domain errors into fixed responses
without exposing database details.
"""

import hashlib
import secrets

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    status,
)
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.dependencies.hr_management_auth import get_hr_management_actor
from app.api.dependencies.profile_images import (
    get_authenticated_profile_image_user,
    get_profile_image_service,
)
from app.database.connection import get_db
from app.domain.hr_roles import HRRole
from app.schemas.hr_account_management import (
    HRAdminChangeRequest,
    HRAdminChangeResponse,
    HRAccountListItem,
    HRAccountListResponse,
    HRAccountCreateRequest,
    HRAccountCreatedResponse,
    ProfileImageUploadResponse,
    TechnicalSupportAccountCreateRequest,
    TechnicalSupportAccountCreatedResponse,
)
from app.services.hr_account_management import (
    HRAuthorizationError,
    HRManagementOperationError,
    HRUsernameConflictError,
    HRTargetNotFoundError,
    create_hr_account,
    create_technical_support_account,
    grant_hr_admin,
    revoke_hr_admin,
    require_hr_management_role,
)
from app.models.user import User
from app.storage.question_image_interface import (
    QuestionImageReadError,
    QuestionImageStorageError,
    QuestionImageWriteError,
)
from app.storage.question_image_service import (
    InvalidQuestionImageError,
    QuestionImageService,
)
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    TechnicalUsernameTakenError,
)
from app.services.user_session import AuthenticatedHR, AuthenticatedUser

router = APIRouter(prefix="/api/v1/hr", tags=["hr-management"])
_HR_ROLES = (HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT)


def _forbidden() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")


def _conflict() -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Conflict")


@router.post("/accounts/{target_user_id}/telegram-access-key")
def issue_telegram_access_key(
    target_user_id: int,
    _actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Issue or rotate a staff key; the raw value is returned once."""
    target = db.get(User, target_user_id)
    allowed_roles = {item.value for item in _HR_ROLES} | {"TechnicalSupport"}
    if target is None or target.role not in allowed_roles:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Staff account not found")
    raw_key = secrets.token_urlsafe(32)
    target.telegram_access_key_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Unable to issue Telegram access key") from None
    return {"telegram_access_key": raw_key}


@router.post(
    "/accounts",
    response_model=HRAccountCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_account(
    request: HRAccountCreateRequest,
    actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
    image_service: QuestionImageService = Depends(get_profile_image_service),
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
            profile_image_reference=request.profile_image_reference,
            profile_image_service=image_service,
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


@router.get("/accounts", response_model=HRAccountListResponse)
def list_accounts(
    search: str | None = Query(default=None, max_length=100),
    account_type: str | None = Query(default=None, pattern="^(HR|TechnicalSupport)$"),
    role: str | None = Query(
        default=None,
        pattern="^(HR|HRAdmin|HRManagement|TechnicalSupport)$",
    ),
    sort: str = Query(default="name", pattern="^(name|username)$"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    _actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
) -> HRAccountListResponse:
    """List safe account profiles for HR managers and HR admins."""

    predicates = [User.role.in_([item.value for item in _HR_ROLES] + ["TechnicalSupport"])]
    if account_type == "HR":
        predicates.append(User.role.in_([item.value for item in _HR_ROLES]))
    elif account_type == "TechnicalSupport":
        predicates.append(User.role == "TechnicalSupport")
    if role is not None:
        predicates.append(User.role == role)
    if search:
        term = f"%{search.strip()}%"
        predicates.append(
            or_(
                User.first_name.ilike(term),
                User.last_name.ilike(term),
                User.username.ilike(term),
            )
        )

    total = db.scalar(select(func.count()).select_from(User).where(*predicates)) or 0
    ordering = (
        (User.username.asc(), User.id.asc())
        if sort == "username"
        else (User.first_name.asc(), User.last_name.asc(), User.id.asc())
    )
    users = db.scalars(
        select(User)
        .where(*predicates)
        .order_by(*ordering)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    items = [
        HRAccountListItem(
            id=user.id,
            username=user.username,
            first_name=user.first_name,
            last_name=user.last_name,
            position=user.position,
            role=user.role,
            account_type=(
                "TechnicalSupport"
                if user.role == "TechnicalSupport"
                else "HR"
            ),
            profile_image_reference=user.profile_image_reference,
            profile_image_url=(
                f"/api/v1/hr/profile-images/{user.profile_image_reference}"
                if user.profile_image_reference
                else None
            ),
            is_system_account=user.is_system_account,
        )
        for user in users
        if user.role is not None
    ]
    return HRAccountListResponse(
        items=items, total=total, page=page, page_size=page_size
    )


@router.post(
    "/technical-support-accounts",
    response_model=TechnicalSupportAccountCreatedResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_technical_account(
    request: TechnicalSupportAccountCreateRequest,
    actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
    image_service: QuestionImageService = Depends(get_profile_image_service),
) -> TechnicalSupportAccountCreatedResponse:
    """Create a TechnicalSupport identity using the shared users table."""

    try:
        user = create_technical_support_account(
            db,
            actor,
            username=request.username,
            password=request.password.get_secret_value(),
            first_name=request.first_name,
            last_name=request.last_name,
            position=request.position,
            profile_image_reference=request.profile_image_reference,
            profile_image_service=image_service,
        )
        db.commit()
    except HRAuthorizationError:
        db.rollback()
        raise _forbidden() from None
    except HRManagementOperationError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid TechnicalSupport account request",
        ) from None
    except (HRUsernameConflictError, IntegrityError):
        db.rollback()
        raise _conflict() from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unable to create TechnicalSupport account",
        ) from None

    return TechnicalSupportAccountCreatedResponse(id=user.id, username=user.username)


@router.post(
    "/profile-images",
    response_model=ProfileImageUploadResponse,
    status_code=status.HTTP_201_CREATED,
)
def upload_profile_image(
    file: UploadFile = File(...),
    _actor: AuthenticatedHR = Depends(get_hr_management_actor),
    image_service: QuestionImageService = Depends(get_profile_image_service),
) -> ProfileImageUploadResponse:
    """Validate and store a profile image; filenames and MIME are not trusted."""

    try:
        stored = image_service.store(file.file)
    except InvalidQuestionImageError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(error),
        ) from None
    except QuestionImageWriteError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Profile image storage is unavailable",
        ) from None
    finally:
        file.file.close()

    return ProfileImageUploadResponse(
        profile_image_reference=stored.identifier,
        profile_image_url=f"/api/v1/hr/profile-images/{stored.identifier}",
    )


@router.get("/profile-images/{image_reference}")
def get_profile_image(
    image_reference: str,
    _actor: AuthenticatedUser = Depends(get_authenticated_profile_image_user),
    image_service: QuestionImageService = Depends(get_profile_image_service),
) -> Response:
    """Return a stored image to an authenticated staff member."""

    try:
        stored = image_service.retrieve(image_reference)
    except (QuestionImageReadError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profile image not found",
        ) from None

    return Response(
        content=stored.content,
        media_type=stored.content_type,
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.delete("/profile-images/{image_reference}", status_code=status.HTTP_204_NO_CONTENT)
def delete_unattached_profile_image(
    image_reference: str,
    _actor: AuthenticatedHR = Depends(get_hr_management_actor),
    db: Session = Depends(get_db),
    image_service: QuestionImageService = Depends(get_profile_image_service),
) -> Response:
    """Remove an uploaded image only when no account currently references it."""

    attached = db.scalar(
        select(User.id).where(User.profile_image_reference == image_reference)
    )
    if attached is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Profile image is in use",
        )
    try:
        image_service.delete(image_reference)
    except (QuestionImageStorageError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profile image not found",
        ) from None
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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
