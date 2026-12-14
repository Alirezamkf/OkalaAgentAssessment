"""Fail-closed authenticated HR reporting endpoint (Issue #55).

Issue #245 defines assessment permissions but does not explicitly grant the
Natural-Language Reporting capability to any HR role. Therefore every HR role
is denied until a product-owner-approved permission is recorded. Candidate and
Technical Support identities are rejected by get_authenticated_hr itself.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.hr_reporting_api import HRReportingRequest, HRReportingResponse
from app.services.hr_reporting_orchestration import (
    HRReportingAgentError,
    HRReportingCalculationError,
    HRReportingParameterError,
    orchestrate_hr_reporting,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-natural-language-reporting"])


def _reporting_forbidden() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Natural-language reporting is not authorized for this HR role.",
    )


@router.post(
    "/reports/natural-language",
    response_model=HRReportingResponse,
)
async def create_natural_language_hr_report(
    payload: HRReportingRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> HRReportingResponse:
    """Accept a Persian HR query, denying access until permission is explicit."""
    # Issue #55 acceptance criterion is fail-closed until Issue #3/approved
    # permission matrix explicitly names reporting roles. Issue #3 was deleted;
    # Issue #245 does not grant this capability. Do not infer it from shared
    # assessment-area access. Keep this guard ahead of classification, SQL or AI.
    del actor, db, payload
    raise _reporting_forbidden()
