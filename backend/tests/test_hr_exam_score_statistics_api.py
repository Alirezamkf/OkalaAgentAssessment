"""Database-free API tests for Issue #46 score statistics access."""

import os
from decimal import Decimal
from types import SimpleNamespace

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.api.dependencies.hr_auth import get_authenticated_hr  # noqa: E402
from app.api.v1.hr_exam_score_statistics import router  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.integrations.agents.hr_reporting_contracts import (  # noqa: E402
    ExamScoreStatisticsAvailable,
    ExamScoreStatisticsEmpty,
)
from app.models.exam import Exam  # noqa: E402
from app.services.exam_score_statistics import ExamScoreStatistics  # noqa: E402


class FakeDB:
    def __init__(self, *, exam_exists: bool = True) -> None:
        self.exam_exists = exam_exists
        self.lookups: list[tuple[type, int]] = []

    def get(self, model: type, identity: int) -> object | None:
        self.lookups.append((model, identity))
        return object() if self.exam_exists else None


def build_client(db: FakeDB, *, authenticated: bool = True) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = lambda: db
    if authenticated:
        app.dependency_overrides[get_authenticated_hr] = lambda: SimpleNamespace(
            hr_user=SimpleNamespace(id=1), role="HR"
        )
    return TestClient(app)


def test_authenticated_hr_can_read_statistics_and_loader_gets_exam_id(monkeypatch) -> None:
    db = FakeDB()
    requested: list[tuple[object, int]] = []
    statistics = ExamScoreStatistics(
        state="available",
        eligible_finalized_score_count=2,
        average_score=Decimal("12.50"),
        minimum_score=Decimal("10.00"),
        maximum_score=Decimal("15.00"),
    )

    def loader(session: object, exam_id: int) -> ExamScoreStatistics:
        requested.append((session, exam_id))
        return statistics

    monkeypatch.setattr(
        "app.api.v1.hr_exam_score_statistics.load_exam_score_statistics", loader
    )

    with build_client(db) as client:
        response = client.get("/api/v1/hr/exams/73/score-statistics")

    assert response.status_code == 200
    assert response.json() == {
        "state": "available",
        "data": {
            "eligible_finalized_score_count": 2,
            "average_score": 12.5,
            "minimum_score": 10.0,
            "maximum_score": 15.0,
        },
    }
    assert '"average_score":12.50' in response.text
    assert requested == [(db, 73)]
    assert db.lookups == [(Exam, 73)]
    assert ExamScoreStatisticsAvailable.model_validate(response.json())


def test_unauthenticated_request_is_rejected_before_exam_lookup() -> None:
    db = FakeDB()

    with build_client(db, authenticated=False) as client:
        response = client.get("/api/v1/hr/exams/73/score-statistics")

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}
    assert db.lookups == []


def test_nonexistent_exam_returns_safe_404_without_loading_statistics(monkeypatch) -> None:
    db = FakeDB(exam_exists=False)
    calls: list[int] = []
    monkeypatch.setattr(
        "app.api.v1.hr_exam_score_statistics.load_exam_score_statistics",
        lambda _db, exam_id: calls.append(exam_id),
    )

    with build_client(db) as client:
        response = client.get("/api/v1/hr/exams/404/score-statistics")

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}
    assert calls == []


def test_empty_statistics_uses_contract_empty_shape(monkeypatch) -> None:
    db = FakeDB()
    monkeypatch.setattr(
        "app.api.v1.hr_exam_score_statistics.load_exam_score_statistics",
        lambda _db, _exam_id: ExamScoreStatistics(
            state="empty", eligible_finalized_score_count=0
        ),
    )

    with build_client(db) as client:
        response = client.get("/api/v1/hr/exams/8/score-statistics")

    assert response.status_code == 200
    assert response.json() == {
        "state": "empty",
        "eligible_finalized_score_count": 0,
    }
    assert ExamScoreStatisticsEmpty.model_validate(response.json())
