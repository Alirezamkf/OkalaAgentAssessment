"""Issue #144: database-free API tests for the recording-session ownership path.

Why this module exists
----------------------
``test_candidate_recording_session_api.py`` proves the same route against a real
SQLite engine. This module drives the actual FastAPI route with fakes instead: a
fake ``Session``, a fake invitation resolution, and fake recording services. No
connection is opened, no table is created, no migration runs, and no query is
executed.

One honest caveat: importing the route module imports
``app.database.connection``, which constructs a SQLAlchemy ``Engine`` object at
import time. ``create_engine`` is lazy and opens no socket, and this module
overrides the ``get_db`` dependency, so no session is ever created and no query
ever reaches that engine. A ``DATABASE_URL`` is set below only because
``app.core.config`` requires one at import; it is never dialled.

What that buys and what it does not
-----------------------------------
It exercises the real request model, the real route body, the real ownership
service, the real response model, and the real exception mapping, which is where
the retry contract actually lives. It cannot prove that ``SELECT ... FOR UPDATE``
serializes two workers; that is a property of PostgreSQL and is out of scope for
a database-free test.

The scenario these tests are built around
-----------------------------------------
Issue #144 makes ``session_id`` the browser-session ownership key. The browser
generates one random UUID per session and resends it on the webcam request, the
screen request, and every retry. The Backend stores only its SHA-256 hash. A
retry carries the same id, so it matches the hash and is idempotent. A second
browser holds a different id, so it cannot match and is refused and recorded.

Why there is no capability here
-------------------------------
An earlier revision of this work added a parallel ``session_capability``
credential. It contradicted the issue, which names ``session_id`` as the
authoritative key, and it broke the real client, which never sends a capability.
The tests below pin that the contract carries ``session_id`` and nothing else.
"""

import os

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

# ``app.core.config`` refuses to import without a DATABASE_URL. A value is
# supplied so the modules under test can be imported; it is never used to open a
# connection, and no engine, session, table, or query is created in this module.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import candidate_recordings
from app.core.exceptions import request_validation_exception_handler
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.models.attempt_event import AttemptEventType
from app.models.recording_metadata import RecordingStatus
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import RecordingSource
from app.services import candidate_reentry, recording_interruption, recording_session
from app.services.candidate_reentry import hash_session_id

ENDPOINT = "/api/v1/candidates/recording-session"
TOKEN = "T" * 43
SESSION_ID = "00000000-0000-0000-0000-000000000001"
OTHER_SESSION_ID = "00000000-0000-0000-0000-000000000002"

# A 64-character lowercase hex value: the shape the removed bootstrap nonce had.
# It must carry no authority of any kind, and it is not a UUID, so it cannot even
# be presented as a session id.
NONCE_LIKE = "a1" * 32

NOW = __import__("datetime").datetime(2026, 12, 11, 9, 0, tzinfo=__import__("datetime").timezone.utc)
DEADLINE = NOW + __import__("datetime").timedelta(minutes=20)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeAttempt:
    """The subset of ``AssessmentAttempt`` the route and service read and write."""

    def __init__(self, *, attempt_id=1, status=AttemptStatus.NOT_STARTED, deadline_at=DEADLINE):
        self.id = attempt_id
        self.status = status
        self.deadline_at = deadline_at
        self.active_session_id_hash = None
        self.session_generation = 0


class FakeInvitation:
    """The invitation fields the route reads before delegating."""

    id = 1
    identity_verified_at = NOW


class FakeInvitationResult:
    def __init__(self, invitation, attempt, outcome):
        self.invitation = invitation
        self.attempt = attempt
        self.outcome = outcome


class FakeConsent:
    """Presence is all the route checks."""


class FakeSession:
    """A ``Session`` stand-in that records what the route and service asked of it.

    ``scalar`` answers the consent lookup, the locked attempt read, and the
    ``Reentered`` lookup, and records whether the attempt read asked for a row
    lock. ``commit``/``rollback`` are counted so a test can prove what the route
    did with the transaction.
    """

    def __init__(self, attempt):
        self.attempt = attempt
        self.added = []
        self.flushes = 0
        self.commits = 0
        self.rollbacks = 0
        self.locked = []

    def scalar(self, statement):
        text = str(statement).upper()
        if "FOR UPDATE" in text:
            self.locked.append(True)
            return self.attempt
        if "ATTEMPT_EVENTS" in text:
            return None
        return FakeConsent()

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        self.flushes += 1

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    @property
    def events(self):
        return [obj for obj in self.added if hasattr(obj, "event_type")]

    @property
    def event_types(self):
        return [obj.event_type for obj in self.events]


class FakeSourceRow:
    """One persisted recording row, as the response projection reads it."""

    def __init__(self, source):
        self.source = source
        self.status = RecordingStatus.PENDING
        self.started_at = None
        self.ended_at = None
        self.media_type = None
        self.file_size_bytes = None


class FakeSessionState:
    """The projection ``get_session`` returns."""

    def __init__(self, sources):
        self.sources = tuple(sources)


class FakeInterruptionState:
    """The projection ``get_interruption_state`` returns."""

    attempt_id = 1
    attempt_status = AttemptStatus.NOT_STARTED
    cumulative_seconds = 0
    remaining_seconds = 120
    over_budget = False
    open_sources = ()
    deadline_at = DEADLINE
    recovery_deadline_at = None
    open_connectivity_sources = ()
    recording_paused = False


def _install_fakes(monkeypatch, attempt, *, invitation_outcome=None):
    """Wire the route to fakes and return the fake session it will use."""

    db = FakeSession(attempt)

    outcome = invitation_outcome or (
        InvitationValidationOutcome.ELIGIBLE
        if attempt.status is AttemptStatus.NOT_STARTED
        else InvitationValidationOutcome.IN_PROGRESS
    )
    monkeypatch.setattr(
        candidate_recordings,
        "validate_invitation_token",
        lambda *a, **k: FakeInvitationResult(FakeInvitation(), attempt, outcome),
    )
    monkeypatch.setattr(
        candidate_recordings,
        "initialize_source",
        lambda db_, request: None,
    )
    monkeypatch.setattr(
        candidate_recordings,
        "get_session",
        lambda db_, attempt_id, session_id: FakeSessionState(
            [FakeSourceRow("webcam"), FakeSourceRow("screen")]
        ),
    )
    monkeypatch.setattr(
        candidate_recordings,
        "get_interruption_state",
        lambda db_, attempt_id: FakeInterruptionState(),
    )
    monkeypatch.setattr(candidate_reentry, "_utc_now", lambda: NOW)
    return db


@pytest.fixture
def api(monkeypatch):
    """A minimal app carrying only the route under test, with a fake session."""

    def _make(attempt, *, invitation_outcome=None):
        db = _install_fakes(monkeypatch, attempt, invitation_outcome=invitation_outcome)
        app = FastAPI()
        app.include_router(candidate_recordings.router)
        # Mirrors ``app.main``: without this handler the app would fall back to
        # FastAPI's default, which echoes an unknown field's value back.
        app.add_exception_handler(
            RequestValidationError, request_validation_exception_handler
        )
        app.dependency_overrides[get_db] = lambda: db
        return TestClient(app), db

    return _make


def post(client, *, session_id=SESSION_ID, source="webcam", extra=None):
    """One browser request, shaped exactly as the contract expects."""

    payload = {"token": TOKEN, "session_id": str(session_id), "source": source}
    if extra:
        payload.update(extra)
    return client.post(ENDPOINT, json=payload)


# ---------------------------------------------------------------------------
# 1. The first request claims ownership
# ---------------------------------------------------------------------------


def test_the_first_request_claims_ownership(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client)

    assert response.status_code == 200
    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash == hash_session_id(SESSION_ID)
    assert len(attempt.active_session_id_hash) == 64
    assert db.commits == 1
    assert db.rollbacks == 0


def test_the_first_request_takes_the_row_lock_before_deciding(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)

    assert db.locked == [True]


def test_the_owner_hash_is_never_returned_in_the_response(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash not in response.text
    assert "active_session_id_hash" not in response.text


def test_the_response_echoes_only_the_callers_own_session_id(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert response.json()["session_id"] == SESSION_ID
    assert OTHER_SESSION_ID not in response.text


def test_the_response_carries_no_capability_slot(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert "session_capability" not in response.json()


# ---------------------------------------------------------------------------
# 2. The same browser: webcam, screen, and retries
# ---------------------------------------------------------------------------


def test_a_retry_with_the_same_session_id_succeeds(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    first = post(client)
    stored = attempt.active_session_id_hash

    again = post(client)

    assert first.status_code == 200
    assert again.status_code == 200
    assert attempt.active_session_id_hash == stored


def test_the_retry_does_not_write_another_hash_or_append_a_blocked_event(api):
    attempt = FakeAttempt()
    client, db = api(attempt)
    post(client)
    flushes_after_first = db.flushes

    post(client)

    assert db.flushes == flushes_after_first
    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED not in db.event_types


def test_the_retry_works_while_the_attempt_is_in_progress(api):
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    client, _ = api(attempt)

    first = post(client)
    again = post(client)

    assert first.status_code == 200
    assert again.status_code == 200


def test_the_webcam_and_screen_requests_share_one_session_id(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    webcam = post(client, source="webcam")
    screen = post(client, source="screen")

    assert webcam.status_code == 200
    assert screen.status_code == 200
    assert db.locked == [True, True]
    assert attempt.active_session_id_hash == hash_session_id(SESSION_ID)


def test_a_retry_claims_an_attempt_whose_hash_was_never_persisted(api):
    """A lost response must not lock the owner out of its own attempt.

    The first claim's transaction never committed, so the row is exactly as it
    was before that request: no owner hash *and* the generation it had. Both
    columns are written by the same claim, so a rollback reverts both -- clearing
    only the hash would simulate a released-but-still-fenced row, which is not a
    state the service can produce. The retry then claims from that pre-claim
    state and the browser keeps its own attempt.
    """

    attempt = FakeAttempt()
    client, _ = api(attempt)
    post(client)
    # Stand in for the transaction that never committed: the row reverts to its
    # pre-claim state, both the hash and the generation.
    attempt.active_session_id_hash = None
    attempt.session_generation = 0

    retry = post(client)

    assert retry.status_code == 200
    assert attempt.active_session_id_hash == hash_session_id(SESSION_ID)


# ---------------------------------------------------------------------------
# 3. A second browser is refused and recorded
# ---------------------------------------------------------------------------


def test_a_second_browser_with_its_own_session_id_is_refused(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    post(client)
    stored = attempt.active_session_id_hash

    intruder = post(client, session_id=OTHER_SESSION_ID)

    assert intruder.status_code == 409
    assert attempt.active_session_id_hash == stored


def test_a_second_browser_is_recorded_as_a_blocked_takeover(api):
    attempt = FakeAttempt()
    client, db = api(attempt)
    post(client)

    post(client, session_id=OTHER_SESSION_ID)

    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED in db.event_types


def test_the_blocked_event_is_committed_so_the_audit_survives_the_refusal(api):
    attempt = FakeAttempt()
    client, db = api(attempt)
    post(client)
    commits_before = db.commits

    post(client, session_id=OTHER_SESSION_ID)

    assert db.commits == commits_before + 1


def test_the_blocked_event_carries_no_ownership_material(api):
    attempt = FakeAttempt()
    client, db = api(attempt)
    post(client)

    post(client, session_id=OTHER_SESSION_ID)

    blocked = [
        obj
        for obj in db.events
        if obj.event_type is AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]
    assert blocked
    for obj in blocked:
        assert obj.event_metadata == {}
        assert SESSION_ID not in str(obj.event_metadata)
        assert OTHER_SESSION_ID not in str(obj.event_metadata)


def test_a_refused_takeover_does_not_echo_the_session_id(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    post(client)

    intruder = post(client, session_id=OTHER_SESSION_ID)

    assert OTHER_SESSION_ID not in intruder.text
    assert attempt.active_session_id_hash not in intruder.text


def test_a_refused_takeover_leaves_the_owner_in_place(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    post(client)

    post(client, session_id=OTHER_SESSION_ID)
    owner_retry = post(client)

    assert owner_retry.status_code == 200


# ---------------------------------------------------------------------------
# 4. The contract carries session_id and nothing else
# ---------------------------------------------------------------------------


def test_a_request_without_a_session_id_is_rejected(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(ENDPOINT, json={"token": TOKEN, "source": "webcam"})

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None


@pytest.mark.parametrize("value", ["not-a-uuid", "", "12345", NONCE_LIKE])
def test_a_malformed_session_id_is_rejected(api, value):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT, json={"token": TOKEN, "session_id": value, "source": "webcam"}
    )

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None


def test_a_nonce_like_extra_value_grants_no_authority(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    post(client)
    stored = attempt.active_session_id_hash

    response = post(client, extra={"nonce": NONCE_LIKE})

    assert response.status_code == 422
    assert attempt.active_session_id_hash == stored


def test_a_capability_field_is_no_longer_part_of_the_contract(api):
    """The parallel credential is gone; sending one is an unknown field."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client, extra={"session_capability": "x" * 43})

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None


def test_a_session_id_sent_under_the_wrong_field_name_is_not_echoed(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={"token": TOKEN, "sessionId": SESSION_ID, "source": "webcam"},
    )

    assert response.status_code == 422
    assert SESSION_ID not in response.text


def test_an_unknown_field_is_rejected_without_echoing_the_session_id(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client, extra={"attempt_id": 1})

    assert response.status_code == 422
    assert SESSION_ID not in response.text


def test_a_validation_error_does_not_echo_the_session_id(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={"token": TOKEN, "session_id": SESSION_ID, "source": "internet"},
    )

    assert response.status_code == 422
    assert SESSION_ID not in response.text


def test_the_request_model_has_no_capability_field():
    fields = candidate_recordings.CandidateRecordingSessionRequest.model_fields

    assert "session_id" in fields
    assert "session_capability" not in fields


# ---------------------------------------------------------------------------
# 5. Ineligible attempts are refused uniformly
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_a_terminal_attempt_is_refused_uniformly(api, status):
    attempt = FakeAttempt(status=status)
    client, _ = api(attempt)

    response = post(client)

    assert response.status_code == 409
    assert attempt.active_session_id_hash is None


def test_an_expired_deadline_is_refused(api):
    attempt = FakeAttempt(
        status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW - __import__("datetime").timedelta(minutes=1),
    )
    client, _ = api(attempt)

    response = post(client)

    assert response.status_code == 409
    assert attempt.active_session_id_hash is None


def test_a_corrupt_persisted_hash_fails_closed(api):
    attempt = FakeAttempt()
    attempt.active_session_id_hash = "not-a-real-hash"
    client, _ = api(attempt)

    response = post(client)

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# 6. Nothing leaks
# ---------------------------------------------------------------------------


def test_no_service_module_logs_anything(api, caplog):
    import logging

    attempt = FakeAttempt()
    client, _ = api(attempt)
    caplog.set_level(logging.DEBUG)

    post(client)
    post(client, session_id=OTHER_SESSION_ID)

    assert SESSION_ID not in caplog.text
    assert OTHER_SESSION_ID not in caplog.text
    assert hash_session_id(SESSION_ID) not in caplog.text
