"""SQLite service tests for HR recording access resolution (Issue #176)."""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.domain.hr_roles import HRRole  # noqa: E402
from app.services.user_session import AuthenticatedHR  # noqa: E402
from app.services.hr_recording_access import (  # noqa: E402
    RecordingAccessAttemptNotFoundError,
    RecordingAccessForbiddenError,
    RecordingAccessMode,
    RecordingAvailability,
    get_attempt_recording_access,
)
from app.storage.recording_access_storage import RecordingResourceStorageError  # noqa: E402


class FakeStorage:
    def __init__(self, *, live=True, finalized=True, fail=False):
        self.live = live
        self.finalized = finalized
        self.fail = fail
        self.live_references = []
        self.finalized_references = []

    def has_live_resource(self, reference):
        self.live_references.append(reference)
        if self.fail:
            raise RecordingResourceStorageError("provider secret must not escape")
        return self.live

    def has_finalized_resource(self, reference):
        self.finalized_references.append(reference)
        if self.fail:
            raise RecordingResourceStorageError("provider secret must not escape")
        return self.finalized


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE assessment_attempts (id INTEGER PRIMARY KEY)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE recording_metadata (id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, started_at DATETIME, ended_at DATETIME, file_size_bytes BIGINT, media_type VARCHAR(100), storage_reference VARCHAR(1024))"
        )
        connection.exec_driver_sql("INSERT INTO assessment_attempts VALUES (11)")
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def add_recording(db, *, recording_id, attempt_id=11, source="webcam", status="Completed", reference="private-ref"):
    db.execute(
        text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) VALUES (:id, :attempt, :source, :status, :reference)"),
        {"id": recording_id, "attempt": attempt_id, "source": source, "status": status, "reference": reference},
    )
    db.commit()


def resolve(db, storage=None, role=HRRole.HR):
    return get_attempt_recording_access(
        db,
        attempt_id=11,
        actor=AuthenticatedHR(hr_user=None, role=role, session=None),
        storage=storage or FakeStorage(),
    )


@pytest.mark.parametrize("role", ["TechnicalSupport", "Candidate", "invalid", None])
def test_non_hr_roles_are_denied_before_attempt_lookup(db, role):
    with pytest.raises(RecordingAccessForbiddenError):
        get_attempt_recording_access(db, attempt_id=999, actor=AuthenticatedHR(hr_user=None, role=role, session=None), storage=FakeStorage())


@pytest.mark.parametrize("role", list(HRRole))
def test_each_approved_hr_role_can_resolve_an_existing_attempt(db, role):
    result = resolve(db, role=role)
    assert result.attempt_id == 11
    assert [item.source for item in result.sources] == ["webcam", "screen"]
    assert all(item.availability is RecordingAvailability.ABSENT for item in result.sources)


def test_missing_attempt_is_not_found_for_hr(db):
    with pytest.raises(RecordingAccessAttemptNotFoundError):
        get_attempt_recording_access(db, attempt_id=999, actor=AuthenticatedHR(hr_user=None, role=HRRole.HR, session=None), storage=FakeStorage())


def test_webcam_and_screen_are_resolved_independently(db):
    add_recording(db, recording_id=1, source="webcam", status="Completed", reference="webcam-ref")
    add_recording(db, recording_id=2, source="screen", status="Failed", reference="screen-ref")
    storage = FakeStorage(finalized=True)
    result = resolve(db, storage)
    webcam, screen = result.sources
    assert webcam.availability is RecordingAvailability.AVAILABLE
    assert webcam.access_mode is RecordingAccessMode.PLAYBACK
    assert screen.availability is RecordingAvailability.UNAVAILABLE
    assert screen.access_mode is None
    assert storage.finalized_references == ["webcam-ref"]


def test_recording_status_uses_live_availability_not_finalized_playback(db):
    add_recording(db, recording_id=1, status="Recording")
    storage = FakeStorage(live=True, finalized=False)
    webcam, _ = resolve(db, storage).sources
    assert webcam.availability is RecordingAvailability.AVAILABLE
    assert webcam.access_mode is RecordingAccessMode.LIVE
    assert storage.live_references == ["private-ref"]
    assert storage.finalized_references == []


@pytest.mark.parametrize(
    "status,expected",
    [
        ("Pending", RecordingAvailability.INCOMPLETE),
        ("Starting", RecordingAvailability.INCOMPLETE),
        ("Interrupted", RecordingAvailability.INCOMPLETE),
        ("Failed", RecordingAvailability.UNAVAILABLE),
    ],
)
def test_non_playable_source_statuses_are_never_resolved(db, status, expected):
    add_recording(db, recording_id=1, status=status)
    storage = FakeStorage()
    webcam, _ = resolve(db, storage).sources
    assert webcam.availability is expected
    assert webcam.access_mode is None
    assert storage.live_references == []
    assert storage.finalized_references == []


def test_completed_recording_requires_storage_finalization_confirmation(db):
    add_recording(db, recording_id=1, status="Completed")
    webcam, _ = resolve(db, FakeStorage(finalized=False)).sources
    assert webcam.availability is RecordingAvailability.INCOMPLETE
    assert webcam.access_mode is None


def test_missing_storage_reference_is_not_fabricated_or_playable(db):
    add_recording(db, recording_id=1, status="Completed", reference=None)
    webcam, _ = resolve(db).sources
    assert webcam.availability is RecordingAvailability.INCOMPLETE
    assert webcam.access_mode is None


def test_storage_failure_fails_closed_without_exposing_provider_details(db):
    add_recording(db, recording_id=1, status="Completed")
    result = resolve(db, FakeStorage(fail=True))
    assert result.sources[0].availability is RecordingAvailability.UNAVAILABLE
    assert "provider secret" not in repr(result)
    assert "private-ref" not in repr(result)


def test_rows_from_another_attempt_are_not_returned(db):
    add_recording(db, recording_id=1, attempt_id=99, status="Completed")
    webcam, screen = resolve(db).sources
    assert webcam.availability is RecordingAvailability.ABSENT
    assert screen.availability is RecordingAvailability.ABSENT


def test_result_never_contains_storage_reference_or_credentials(db):
    add_recording(db, recording_id=1, status="Completed")
    result = resolve(db)
    assert "private-ref" not in repr(result)
    assert "storage_reference" not in repr(result)
    assert "credentials" not in repr(result)



def test_service_does_not_mutate_attempt_or_recording_metadata(db):
    add_recording(db, recording_id=1, status="Completed")
    before = db.execute(
        text("SELECT status, storage_reference FROM recording_metadata WHERE id = 1")
    ).one()

    resolve(db, FakeStorage(finalized=True))

    after = db.execute(
        text("SELECT status, storage_reference FROM recording_metadata WHERE id = 1")
    ).one()
    assert after == before


def test_untrusted_actor_object_is_rejected(db):
    with pytest.raises(RecordingAccessForbiddenError):
        get_attempt_recording_access(
            db,
            attempt_id=11,
            actor="HR",
            storage=FakeStorage(),
        )
