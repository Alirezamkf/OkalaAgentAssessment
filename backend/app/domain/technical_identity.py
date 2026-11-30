"""Staff identity kinds resolved by the backend (Issue #250).

These values are the backend's authoritative identity kinds. They are never
supplied by a client: the authentication service decides which kind an account
is from trusted persisted records, and every authorization dependency checks
that kind explicitly.

``TECHNICAL_TEAM`` is deliberately distinct from the HR roles in
``app.domain.hr_roles`` and from the candidate identity. A Technical Team
identity is not an HR identity and must never be interpreted as one.
"""

from enum import Enum


class StaffIdentityKind(str, Enum):
    """The staff identity kinds the backend can authenticate."""

    HR = "HR"
    TECHNICAL_TEAM = "TECHNICAL_TEAM"
