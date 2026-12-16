"""Endpoint tests for the HR attempt recording availability API (Issue #177)."""

import os
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.recording_access_storage import (  # noqa: E402
    get_recording_resource_storage,
    LocalRecordingResourceStorage,
)
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402
from app.services.candidate_recording_media import (  # noqa: E402
    finalize_recording,
    persist_chunk,
    recording_root,
)

URL = "/api/v1/hr/exams/{exam_id}/attempts/{attempt_id}/recordings"
MEDIA_URL = URL + "/{source}/media"
PASSWORD_HASH = "not-used-by-session-validation"


class FakeStorage:
    def __init__(self, *, live=True, finalized=True, fail=False):
        self.live = live
        self.finalized = finalized
        self.fail = fail
        self.calls = []

    def has_live_resource(self, reference):
        self.calls.append(("live", reference))
        if self.fail:
            from app.storage.recording_access_storage import RecordingResourceStorageError
            raise RecordingResourceStorageError("private provider failure")
        return self.live

    def has_finalized_resource(self, reference):
        self.calls.append(("finalized", reference))
        if self.fail:
            from app.storage.recording_access_storage import RecordingResourceStorageError
            raise RecordingResourceStorageError("private provider failure")
        return self.finalized

    def finalized_size(self, reference):
        return len(b"private-webm") if self.finalized else None

    def stream_finalized_resource(self, reference, start, length, chunk_size=1024 * 1024):
        return iter((b"private-webm"[start:start + length],))


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, display_name VARCHAR(255), profile_image_reference VARCHAR(500), is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE exams (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, status VARCHAR(20) NOT NULL DEFAULT 'Created', duration_minutes INTEGER NOT NULL DEFAULT 25, available_from DATETIME NOT NULL, available_until DATETIME NOT NULL)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE assessment_attempts (id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, candidate_id INTEGER NOT NULL, exam_invitation_id INTEGER NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'Submitted', created_at DATETIME NOT NULL, started_at DATETIME, completed_at DATETIME, deadline_at DATETIME, current_question_position INTEGER, official_score NUMERIC(10,2), max_score NUMERIC(10,2), hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', hr_decided_by_id INTEGER, hr_decision_updated_at DATETIME, active_session_id_hash VARCHAR(64), previous_session_id_hash VARCHAR(64), session_generation INTEGER NOT NULL DEFAULT 0, session_lease_expires_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE recording_metadata (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, started_at DATETIME, ended_at DATETIME, file_size_bytes BIGINT, media_type VARCHAR(100), storage_reference VARCHAR(1024))"
        )
        connection.exec_driver_sql(
            "INSERT INTO exams (id, name, status, duration_minutes, available_from, available_until) VALUES (100, 'Exam 100', 'Published', 25, '2026-01-01', '2027-01-01'), (200, 'Exam 200', 'Published', 25, '2026-01-01', '2027-01-01')"
        )
        connection.exec_driver_sql(
            "INSERT INTO assessment_attempts (id, exam_id, candidate_id, exam_invitation_id, created_at) VALUES (11, 100, 1, 11, '2026-01-01'), (22, 200, 2, 22, '2026-01-01'), (33, 100, 3, 33, '2026-01-01')"
        )
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    storage = FakeStorage()
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_recording_resource_storage] = lambda: storage
    try:
        yield TestClient(app), storage
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


def auth(db, role=HRRole.HR):
    user = __import__("app.models.user", fromlist=["User"]).User(
        username=f"hr-{role.value}",
        password_hash=PASSWORD_HASH,
        first_name="HR",
        last_name="User",
        position="Recruiter",
        role=role.value,
    )
    db.add(user)
    db.commit()
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_authorized_hr_receives_independent_webcam_and_screen_metadata(client, db, role):
    http, storage = client
    headers = auth(db, role)
    db.execute(
        text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (1, 11, 'webcam', 'Completed', 'private-webcam-ref'), (2, 11, 'screen', 'Recording', 'private-screen-ref')")
    )
    db.commit()

    response = http.get(URL.format(exam_id=100, attempt_id=11), headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["exam_id"] == 100
    assert body["attempt_id"] == 11
    assert [item["source"] for item in body["recordings"]] == ["webcam", "screen"]
    assert [item["availability"] for item in body["recordings"]] == ["available", "available"]
    assert [item["access_mode"] for item in body["recordings"]] == ["playback", "live"]
    assert storage.calls == [
        ("finalized", "private-webcam-ref"),
        ("live", "private-screen-ref"),
    ]
    for secret in ("private-webcam-ref", "private-screen-ref", "storage_reference", "credentials"):
        assert secret not in response.text


def test_missing_recordings_are_reported_independently(client, db):
    http, _ = client
    response = http.get(URL.format(exam_id=100, attempt_id=11), headers=auth(db))
    assert response.status_code == 200
    assert response.json()["recordings"] == [
        {"recording_id": None, "source": "webcam", "status": None, "availability": "absent", "access_mode": None},
        {"recording_id": None, "source": "screen", "status": None, "availability": "absent", "access_mode": None},
    ]


def test_attempt_from_another_exam_is_not_found(client, db):
    http, storage = client
    response = http.get(URL.format(exam_id=100, attempt_id=22), headers=auth(db))
    assert response.status_code == 404
    assert response.json() == {"detail": "Attempt not found"}
    assert storage.calls == []


def test_unknown_attempt_is_not_found(client, db):
    http, _ = client
    response = http.get(URL.format(exam_id=100, attempt_id=999), headers=auth(db))
    assert response.status_code == 404


def test_non_hr_and_missing_authentication_are_rejected(client, db):
    http, _ = client
    candidate = __import__("app.models.user", fromlist=["User"]).User(
        username="candidate",
        password_hash=PASSWORD_HASH,
        first_name="Candidate",
        last_name="User",
        position="Candidate",
        role="Candidate",
    )
    db.add(candidate)
    db.commit()
    issued = issue_session(db, candidate.id)
    db.commit()
    denied = http.get(
        URL.format(exam_id=100, attempt_id=11),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )
    missing = http.get(URL.format(exam_id=100, attempt_id=11))
    assert denied.status_code == 401
    assert missing.status_code == 401
    media_denied = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )
    assert media_denied.status_code == 401


def test_hr_media_endpoint_supports_authenticated_byte_ranges(client, db):
    http, _ = client
    db.execute(text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (9, 11, 'webcam', 'Completed', 'private-webcam-ref')"))
    db.commit()

    response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers={**auth(db), "Range": "bytes=2-5"},
    )

    assert response.status_code == 206
    assert response.content == b"ivat"
    assert response.headers["content-range"] == "bytes 2-5/12"
    assert response.headers["accept-ranges"] == "bytes"
    assert "private-webcam-ref" not in response.text


def test_hr_media_route_streams_a_real_finalized_file_and_returns_404_after_removal(
    client, db, monkeypatch, tmp_path
):
    http, _ = client
    monkeypatch.setenv("CANDIDATE_RECORDING_STORAGE_DIR", str(tmp_path))
    webm = (Path(__file__).parent / "fixtures" / "test-vp9.webm").read_bytes()
    midpoint = len(webm) // 2
    persist_chunk(
        attempt_id=11, source="webcam", chunk_index=1,
        upload=BytesIO(webm[midpoint:]),
    )
    persist_chunk(
        attempt_id=11, source="webcam", chunk_index=0,
        upload=BytesIO(webm[:midpoint]),
    )
    reference, size, media_type = finalize_recording(attempt_id=11, source="webcam")
    db.execute(
        text("INSERT INTO recording_metadata (id, attempt_id, source, status, file_size_bytes, media_type, storage_reference) VALUES (99, 11, 'webcam', 'Completed', :size, :media_type, :reference)"),
        {"size": size, "media_type": media_type, "reference": reference},
    )
    db.commit()
    app.dependency_overrides[get_recording_resource_storage] = LocalRecordingResourceStorage
    headers = auth(db)

    response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers=headers,
    )
    assert response.status_code == 200
    assert response.content == webm
    assert response.headers["content-type"].startswith("video/webm")
    assert reference not in response.text
    assert str(tmp_path) not in response.text

    (recording_root() / reference).unlink()
    missing = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers=headers,
    )
    assert missing.status_code == 404
    assert str(tmp_path) not in missing.text


@pytest.mark.parametrize("range_header", ["bytes=99-", "bytes=4-2", "bytes=-0", "items=0-1", "bytes=0-1,4-5"])
def test_hr_media_endpoint_rejects_invalid_ranges(client, db, range_header):
    http, _ = client
    db.execute(text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (19, 11, 'webcam', 'Completed', 'private-webcam-ref')"))
    db.commit()

    response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers={**auth(db), "Range": range_header},
    )

    assert response.status_code == 416
    assert response.headers["content-range"] == "bytes */12"
    assert "private-webcam-ref" not in response.text


def test_hr_media_endpoint_rejects_missing_auth_and_cross_exam_attempt(client, db):
    http, _ = client
    path = MEDIA_URL.format(exam_id=100, attempt_id=22, source="webcam")
    assert http.get(path).status_code == 401
    assert http.get(path, headers=auth(db)).status_code == 404


def test_hr_media_route_cannot_read_another_attempt_in_the_same_exam(client, db):
    http, _ = client
    db.execute(text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (39, 33, 'webcam', 'Completed', 'private-other-attempt-ref')"))
    db.commit()

    response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers=auth(db),
    )

    assert response.status_code == 404
    assert "private-other-attempt-ref" not in response.text
    assert "storage_reference" not in response.text


def test_hr_media_route_rejects_unknown_source(client, db):
    http, _ = client
    response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="internal"),
        headers=auth(db),
    )
    assert response.status_code == 422


def test_technical_support_is_not_authorized(client, db):
    http, _ = client
    tech = __import__("app.models.user", fromlist=["User"]).User(
        username="technical-support",
        password_hash=PASSWORD_HASH,
        first_name="Technical",
        last_name="Support",
        position="Support",
        role="TechnicalSupport",
    )
    db.add(tech)
    db.commit()
    issued = issue_session(db, tech.id)
    db.commit()
    response = http.get(
        URL.format(exam_id=100, attempt_id=11),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )
    assert response.status_code == 401
    media_response = http.get(
        MEDIA_URL.format(exam_id=100, attempt_id=11, source="webcam"),
        headers={"Authorization": f"Bearer {issued.raw_token}"},
    )
    assert media_response.status_code == 401


def test_storage_failure_fails_closed_without_leaking_provider_details(client, db):
    http, storage = client
    storage.fail = True
    headers = auth(db)
    db.execute(
        text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (1, 11, 'webcam', 'Completed', 'private-ref')")
    )
    db.commit()

    response = http.get(URL.format(exam_id=100, attempt_id=11), headers=headers)

    assert response.status_code == 200
    assert response.json()["recordings"][0]["availability"] == "unavailable"
    assert "private provider failure" not in response.text
    assert "private-ref" not in response.text


@pytest.mark.parametrize("exam_id,attempt_id", [(0, 11), (-1, 11), (100, 0)])
def test_non_positive_route_identifiers_are_rejected(client, db, exam_id, attempt_id):
    http, _ = client
    response = http.get(
        URL.format(exam_id=exam_id, attempt_id=attempt_id),
        headers=auth(db),
    )
    assert response.status_code == 422
