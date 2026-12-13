"""Authenticated HR endpoint for recording an attempt decision (Issue #162).

The handler is a translation layer and nothing more. Every rule that decides
whether a decision may be recorded -- who may record it, which values are
allowed, which attempt statuses accept one, and how the three columns are
written -- belongs to ``record_hr_decision`` from Issue #161. Duplicating any of
it here would create a second place to keep correct, so this module does not
re-check a status, a role, or a decision value.

What the handler does own is the transaction boundary. The service flushes and
returns without committing, following the project's convention that the caller
owns the unit of work, so the commit and every rollback live here.

Error mapping
-------------
Each failure becomes one fixed status and one fixed message. No exception text,
SQL, parameter value, or driver message reaches the client, and the mapping is
exhaustive over the service's error classes so an unmapped domain error cannot
escape as an unhandled 500 with a traceback in the response.

``422`` is produced by the request schema rather than by this module: the
decision field is a ``Literal`` over the three recordable values, so ``Unset``
and any unknown value are refused before the handler runs. The service refuses
them too, which is what the ``HRAttemptDecisionInvalidDecisionError`` mapping
below covers -- a caller reaching the service by another path still cannot
record ``Unset``.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.schemas.hr_attempt_decision import (
    HRAttemptDecisionRequest,
    HRAttemptDecisionResponse,
)
from app.services.hr_attempt_decision import (
    HRAttemptDecisionAuthorizationError,
    HRAttemptDecisionIneligibleStatusError,
    HRAttemptDecisionInvalidDecisionError,
    HRAttemptDecisionNotFoundError,
    record_hr_decision,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-attempt-decision"])


@router.post(
    "/attempts/{attempt_id}/decision",
    response_model=HRAttemptDecisionResponse,
    status_code=status.HTTP_200_OK,
)
def record_attempt_decision(
    attempt_id: int,
    request: HRAttemptDecisionRequest,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> HRAttemptDecisionResponse:
    """Record or replace the latest HR decision on one assessment attempt.

    ``actor`` is passed to the service unchanged. The administrator id recorded
    on the attempt is read from that identity inside the service, so this handler
    never touches it and the request body has no field that could supply one.

    The response is built from the persisted attempt the service returns, not
    from the request, so the decision, administrator, and timestamp a client sees
    are the ones actually written.
    """

    try:
        attempt = record_hr_decision(
            db,
            actor,
            attempt_id=attempt_id,
            decision=request.decision,
        )
        db.commit()
    except HRAttemptDecisionAuthorizationError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Recording an HR decision is not permitted",
        ) from None
    except HRAttemptDecisionInvalidDecisionError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid HR decision",
        ) from None
    except HRAttemptDecisionNotFoundError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Attempt not found",
        ) from None
    except HRAttemptDecisionIneligibleStatusError:
        # The status itself is not echoed. It is not sensitive, but the fixed
        # message keeps every 409 identical, so a client cannot use the response
        # to probe an attempt's lifecycle state it is not entitled to read.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Attempt status does not allow an HR decision",
        ) from None
    except SQLAlchemyError:
        # Covers a failure inside the service (already rolled back there, rolled
        # back again here harmlessly) and a failure at commit, which the service
        # cannot see. Either way no partial decision survives.
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="HR decision could not be recorded",
        ) from None

    return HRAttemptDecisionResponse(
        attempt_id=attempt.id,
        hr_decision=attempt.hr_decision,
        hr_decided_by_id=attempt.hr_decided_by_id,
        hr_decision_updated_at=attempt.hr_decision_updated_at,
    )
