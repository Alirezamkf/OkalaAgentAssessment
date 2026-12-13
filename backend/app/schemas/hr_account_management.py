"""Strict request/response contracts for HR account management (Issue #245).

These models deliberately omit any client-selectable identity, account source,
or HRManagement role. The actor and target are resolved by the backend from
persisted data and the authenticated session.
"""

from typing import Literal

from pydantic import Field, SecretStr, field_validator

from app.domain.hr_roles import HRRole
from app.schemas.base import StrictModel


class HRAccountCreateRequest(StrictModel):
    """Fields approved for creating an ordinary HR account."""

    username: str = Field(min_length=1, max_length=100)
    password: SecretStr = Field(min_length=1, max_length=255)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    position: str = Field(min_length=1, max_length=150)
    role: HRRole = HRRole.HR
    profile_image_reference: str | None = Field(default=None, max_length=500)

    @field_validator(
        "username", "first_name", "last_name", "position", mode="before"
    )
    @classmethod
    def reject_blank_values(cls, value: str) -> str:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Field must not be blank")
        return value

    @field_validator("password")
    @classmethod
    def reject_blank_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Password must not be blank")
        return value

    @field_validator("profile_image_reference")
    @classmethod
    def reject_blank_profile_reference(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Profile image reference must not be blank")
        return value


class HRAccountCreatedResponse(StrictModel):
    """Safe confirmation of a created HR account."""

    id: int
    username: str
    role: HRRole
    status: str = "created"


class TechnicalSupportAccountCreateRequest(StrictModel):
    """Create a technical account; its role is selected only by the backend."""

    username: str = Field(min_length=1, max_length=100)
    password: SecretStr = Field(min_length=1, max_length=255)
    first_name: str = Field(min_length=1, max_length=100)
    last_name: str = Field(min_length=1, max_length=100)
    position: str = Field(min_length=1, max_length=150)
    profile_image_reference: str | None = Field(default=None, max_length=500)

    @field_validator(
        "username", "first_name", "last_name", "position", mode="before"
    )
    @classmethod
    def reject_blank_values(cls, value: str) -> str:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Field must not be blank")
        return value

    @field_validator("password")
    @classmethod
    def reject_blank_password(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("Password must not be blank")
        return value

    @field_validator("profile_image_reference")
    @classmethod
    def reject_blank_profile_reference(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Profile image reference must not be blank")
        return value


class TechnicalSupportAccountCreatedResponse(StrictModel):
    id: int
    username: str
    role: Literal["TechnicalSupport"] = "TechnicalSupport"
    status: str = "created"


class HRAccountListItem(StrictModel):
    id: int
    username: str
    first_name: str
    last_name: str
    position: str
    role: HRRole | Literal["TechnicalSupport"]
    account_type: Literal["HR", "TechnicalSupport"]
    profile_image_reference: str | None
    profile_image_url: str | None
    is_system_account: bool


class HRAccountListResponse(StrictModel):
    items: list[HRAccountListItem]
    total: int
    page: int
    page_size: int


class ProfileImageUploadResponse(StrictModel):
    profile_image_reference: str
    profile_image_url: str


class HRAdminChangeRequest(StrictModel):
    """The target account for an HRAdmin grant or revocation."""

    target_hr_user_id: int = Field(gt=0)


class HRAdminChangeResponse(StrictModel):
    """Safe confirmation of an HRAdmin grant or revocation."""

    target_hr_user_id: int
    role: HRRole
    status: str
