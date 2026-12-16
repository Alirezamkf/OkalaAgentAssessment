from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware

from app.api.dependencies.agent_client import AGENT_SERVICE_CLIENT_STATE_KEY
from app.api.v1.auth import router as auth_router
from app.api.v1.assistant_chat import router as assistant_chat_router
from app.api.v1.candidates import router as candidates_router
from app.api.v1.candidate_assessment_start import router as candidate_assessment_start_router
from app.api.v1.candidate_recordings import router as candidate_recordings_router
from app.api.v1.candidate_reentry import router as candidate_reentry_router
from app.api.v1.exams import router as exams_router
from app.api.v1.exam_template_questions import (
    router as exam_template_questions_router,
)
from app.api.v1.exam_templates import router as exam_templates_router
from app.api.v1.question_images import router as question_images_router
from app.api.v1.question_assistant import router as question_assistant_router
from app.api.v1.hr_exam_event_export import router as hr_exam_event_export_router
from app.api.v1.hr_accounts import router as hr_accounts_router
from app.api.v1.hr_attempt_decision import router as hr_attempt_decision_router
from app.api.v1.hr_exam_attempt_listing import router as hr_exam_attempt_listing_router
from app.api.v1.hr_attempt_event_summary import router as hr_attempt_event_summary_router
from app.api.v1.hr_assessment_attempt_details import router as hr_assessment_attempt_details_router
from app.api.v1.hr_recording_access import router as hr_recording_access_router
from app.api.v1.hr_exam_score_statistics import router as hr_exam_score_statistics_router
from app.api.v1.technical import router as technical_router
from app.api.v1.telegram_linking import router as telegram_linking_router
from app.api.v1.telegram_assessment import router as telegram_assessment_router
from app.core.correlation import CorrelationIdMiddleware
from app.core.exceptions import (
    request_validation_exception_handler,
    unhandled_exception_handler,
)
from app.core.config import settings
from app.integrations.agents.agent_client import AgentServiceClient


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the one Agent Service client for the application's lifetime.

    The client is created here and closed on shutdown, so every request reuses
    one connection pool instead of building and discarding its own. Creation
    cannot fail on a missing shared secret: the client only raises when a
    protected call is actually attempted, which keeps the rest of the product
    running when the Agent Service is unconfigured or down.
    """

    client = AgentServiceClient.from_settings()
    setattr(app.state, AGENT_SERVICE_CLIENT_STATE_KEY, client)
    try:
        yield
    finally:
        await client.aclose()


app = FastAPI(
    title="Okala Agent Assessment API",
    version="1.0.0",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(CorrelationIdMiddleware)

# Issue #144: FastAPI's default validation handler echoes the rejected value of
# an unknown field, which can be a live session capability. This handler drops
# that value and keeps the error type, location, and message.
app.add_exception_handler(
    RequestValidationError, request_validation_exception_handler
)
# Technical Support operational visibility: an unexpected error is recorded as
# an event (type name and route only) and still answered with a bare 500.
app.add_exception_handler(Exception, unhandled_exception_handler)


app.include_router(auth_router)
app.include_router(assistant_chat_router)
app.include_router(hr_accounts_router)
app.include_router(hr_attempt_decision_router)
app.include_router(hr_exam_attempt_listing_router)
app.include_router(hr_attempt_event_summary_router)
app.include_router(hr_assessment_attempt_details_router)
app.include_router(hr_recording_access_router)
app.include_router(hr_exam_score_statistics_router)
app.include_router(candidates_router)
app.include_router(candidate_assessment_start_router)
app.include_router(candidate_recordings_router)
app.include_router(candidate_reentry_router)
app.include_router(hr_exam_event_export_router)
app.include_router(exams_router)
app.include_router(exam_templates_router)
app.include_router(exam_template_questions_router)
app.include_router(question_images_router)
app.include_router(question_assistant_router)
app.include_router(technical_router)
app.include_router(telegram_linking_router)
app.include_router(telegram_assessment_router)


@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "healthy", "service": "backend"}
