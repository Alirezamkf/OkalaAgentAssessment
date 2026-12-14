"""Fail-closed authorization and request-boundary tests for Issue #55."""

import os
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.api.v1.hr_natural_language_reporting import router
from app.database.connection import get_db
from app.services import hr_reporting_orchestration


def build_client(*, authenticated=True):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: object()
    if authenticated:
        app.dependency_overrides[get_authenticated_hr] = lambda: SimpleNamespace(
            hr_user=SimpleNamespace(id=1), role="HR"
        )
    return TestClient(app)


def test_authenticated_hr_is_denied_until_reporting_permission_is_explicit(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("denied requests must not classify, query, or call Agent")
    monkeypatch.setattr(hr_reporting_orchestration, "orchestrate_hr_reporting", forbidden)

    with build_client() as client:
        response = client.post(
            "/api/v1/hr/reports/natural-language",
            json={"query": "تعداد تلاش‌ها به تفکیک وضعیت"},
        )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "Natural-language reporting is not authorized for this HR role."
    }


def test_unauthenticated_request_is_rejected_before_reporting():
    with build_client(authenticated=False) as client:
        response = client.post(
            "/api/v1/hr/reports/natural-language",
            json={"query": "تعداد تلاش‌ها به تفکیک وضعیت"},
        )

    assert response.status_code == 401


def test_request_rejects_blank_query_and_unknown_fields():
    with build_client() as client:
        blank = client.post(
            "/api/v1/hr/reports/natural-language",
            json={"query": "   "},
        )
        extra = client.post(
            "/api/v1/hr/reports/natural-language",
            json={"query": "تعداد تلاش‌ها به تفکیک وضعیت", "candidate_id": 7},
        )

    assert blank.status_code == 422
    assert extra.status_code == 422
