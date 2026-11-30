"""Strict request/response contracts for HR account management (Issue #245).

These models deliberately omit any client-selectable identity, account source,
or HRManagement role. The actor and target are resolved by the backend from
persisted data and the authenticated session.
"""

from pydantic import Field, SecretStr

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


class HRAccountCreatedResponse(StrictModel):
    """Safe confirmation of a created HR account."""

    id: int
    username: str
    role: HRRole
    status: str = "created"


class HRAdminChangeRequest(StrictModel):
    """The target account for an HRAdmin grant or revocation."""

    target_hr_user_id: int = Field(gt=0)


class HRAdminChangeResponse(StrictModel):
    """Safe confirmation of an HRAdmin grant or revocation."""

    target_hr_user_id: int
    role: HRRole
    status: str
