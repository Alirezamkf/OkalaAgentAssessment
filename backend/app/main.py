from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.auth import router as auth_router
from app.api.v1.candidates import router as candidates_router
from app.api.v1.hr_accounts import router as hr_accounts_router
from app.api.v1.technical import router as technical_router
from app.core.correlation import CorrelationIdMiddleware
from app.core.config import settings

app = FastAPI(title="Okala Agent Assessment API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(CorrelationIdMiddleware)


app.include_router(auth_router)
app.include_router(hr_accounts_router)
app.include_router(candidates_router)
app.include_router(technical_router)


@app.get("/api/v1/health")
def health() -> dict[str, str]:
    return {"status": "healthy", "service": "backend"}
