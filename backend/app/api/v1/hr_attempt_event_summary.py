"""HR attempt event summary endpoint (Issue #37).

Exposes the AI-FR-01 summary of one attempt's recorded events to an
authenticated HR actor. The handler is thin: authentication, attempt existence,
orchestration, and error translation only. It retrieves and returns; it never
persists, caches, or fabricates a summary, and never mutates event data.

Authorization
-------------
AI-FR-02 shows the summary only to HR and never publishes it to the candidate.
The approved PRD role table gives its single HR Admin role both event viewing and
the two AI capabilities, and the three persisted HR roles (``HR``, ``HRAdmin``,
``HRManagement``) share those assessment permissions. Any authenticated HR actor
may therefore read a summary.

Technical Support and Candidate identities are excluded structurally rather than
by a check here: ``get_authenticated_hr`` only ever resolves an HR session to an
``AuthenticatedHR``, so neither identity can reach this handler at all. The role
is read from persisted server-side state and is never taken from the request.

Attempt existence
-----------------
The Issue #35 provider returns an empty request for an unknown attempt, and the
Issue #36 orchestration service turns that into an ``empty`` summary. Without an
explicit existence check a nonexistent attempt would answer 200 with an empty
summary and mask a 404. The attempt is loaded first, and orchestration runs only
once it is known to exist.

Response semantics
------------------
``empty`` and ``insufficient_data`` are successful outcomes defined by the
Issue #32 contract, not errors. An attempt with no events and an attempt with too
few events both answer 200 carrying the contract's own status, so the raw event
list stays available to the caller. Only genuine failures become HTTP errors, and
every one of them uses a fixed safe message: no exception text, prompt, provider
detail, credential, or SQL reaches the client.
"""

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.api.dependencies.agent_client import get_agent_service_client
from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.integrations.agents.agent_client import (
    AgentServiceAuthenticationNotConfiguredError,
    AgentServiceClient,
    AgentServiceHTTPError,
    AgentServiceResponseError,
    AgentServiceTimeoutError,
    AgentServiceUnavailableError,
)
from app.integrations.agents.contracts import AttemptEventSummaryResponse
from app.models.assessment_attempt import AssessmentAttempt
from app.services.attempt_event_provider import (
    InvalidAttemptEventDurationError,
    UnknownAttemptEventTypeError,
)
from app.services.attempt_event_summary import summarize_attempt_events
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["hr-attempt-event-summary"])

# A summary is generated per request and never stored by the Backend, so no
# cache, proxy, or browser may retain it either.
CACHE_CONTROL_HEADER = "Cache-Control"
NO_STORE = "no-store"


def _attempt_not_found() -> HTTPException:
    """Return a fresh 404 for each missing attempt.

    A shared exception instance would retain request state across requests, so
    every failure builds its own.
    """

    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="Attempt not found",
    )


@router.get(
    "/attempts/{attempt_id}/event-summary",
    response_model=AttemptEventSummaryResponse,
)
async def get_attempt_event_summary(
    attempt_id: int,
    response: Response,
    actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
    client: AgentServiceClient = Depends(get_agent_service_client),
) -> AttemptEventSummaryResponse:
    """Return the AI-FR-01 event summary for one attempt.

    ``actor`` is not consulted beyond authentication: the approved role matrix
    grants every HR role the same assessment permissions, and the dependency has
    already resolved the role from persisted state and rejected every non-HR
    identity before this body runs.

    The attempt must exist before orchestration is attempted, so a nonexistent
    attempt is a 404 rather than an empty summary.

    Every successful outcome, including ``empty`` and ``insufficient_data``,
    carries ``Cache-Control: no-store``.
    """

    if db.get(AssessmentAttempt, attempt_id) is None:
        raise _attempt_not_found()

    try:
        summary = await summarize_attempt_events(db, attempt_id, client=client)
    except (
        AgentServiceUnavailableError,
        AgentServiceAuthenticationNotConfiguredError,
    ):
        # An unconfigured credential is a Backend deployment problem, but it is
        # indistinguishable to the caller from an Agent that is not answering,
        # and both mean "the summary is not available right now".
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Agent Service is unavailable.",
        ) from None
    except AgentServiceTimeoutError:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Agent Service request timed out.",
        ) from None
    except AgentServiceResponseError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Agent Service returned an invalid response.",
        ) from None
    except AgentServiceHTTPError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Agent Service could not complete the request.",
        ) from None
    except (UnknownAttemptEventTypeError, InvalidAttemptEventDurationError):
        # Stored event data that violates the approved contract is a server-side
        # data defect. Report it without naming the column, value, or query.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Event data could not be read",
        ) from None

    # A generated summary is per-request output about one candidate's attempt.
    # It is never persisted or cached by the Backend, and an intermediary must
    # not keep a copy either, so every successful outcome forbids storage. The
    # header is set only here: an error response carries no summary to protect.
    response.headers[CACHE_CONTROL_HEADER] = NO_STORE
    return summary
