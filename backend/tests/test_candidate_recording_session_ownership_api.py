"""Issue #144: database-free API tests for the recording-session ownership path.

Why this module exists
----------------------
``test_candidate_recording_session_api.py`` proves the same route against a real
SQLite engine. Issue #144's constraints forbid any database connection or
database-backed test, so this module drives the actual FastAPI route with fakes
instead: a fake ``Session``, a fake invitation resolution, and fake recording
services. No connection is opened, no table is created, no migration runs, and
no query is executed.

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
The first ``POST /api/v1/candidates/recording-session`` persists the capability
digest and then returns the raw capability. If that response never reaches the
browser, the attempt is owned by a browser that cannot prove it. The browser
must be able to retry with the same bootstrap nonce and receive the identical
capability, while a different browser must not be able to claim the attempt.
"""

import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# ``app.core.config`` refuses to import without a DATABASE_URL. A value is
# supplied so the modules under test can be imported; it is never used to open a
# connection, and no engine, session, table, or query is created in this module.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.v1 import candidate_recordings
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus
from app.models.attempt_event import AttemptEventType
from app.models.recording_metadata import RecordingStatus
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.schemas.recording_session import RecordingSource
from app.services import candidate_reentry, recording_interruption, recording_session
from app.services.session_capability import derive_session_capability

ENDPOINT = "/api/v1/candidates/recording-session"
TOKEN = "T" * 43
SESSION_ID = "00000000-0000-0000-0000-000000000001"

# A 64-character lowercase hex bootstrap nonce, the shape the contract requires.
NONCE = "a1" * 32
OTHER_NONCE = "b2" * 32

# The dedicated Backend secret. Not an invitation token, not a database
# credential, not the Agent Service shared secret.
DERIVATION_KEY = "k" * 48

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

    ``scalar`` answers the consent lookup and the locked attempt read, and records
    whether the attempt read asked for a row lock. ``commit``/``rollback`` are
    counted so a test can prove what the route did with the transaction.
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

    def _make(attempt, *, invitation_outcome=None, derivation_key=DERIVATION_KEY):
        db = _install_fakes(monkeypatch, attempt, invitation_outcome=invitation_outcome)
        monkeypatch.setattr(
            candidate_recordings,
            "load_session_capability_derivation_secret",
            lambda: None if derivation_key is None else _Secret(derivation_key),
        )
        app = FastAPI()
        app.include_router(candidate_recordings.router)
        app.dependency_overrides[get_db] = lambda: db
        return TestClient(app), db

    return _make


class _Secret:
    """The tiny slice of ``SecretStr`` the route uses."""

    def __init__(self, value):
        self._value = value

    def get_secret_value(self):
        return self._value


def post(client, *, nonce=NONCE, capability=None, source="webcam"):
    """One browser request, shaped exactly as the contract expects."""

    payload = {"token": TOKEN, "session_id": SESSION_ID, "source": source}
    if nonce is not None:
        payload["bootstrap_nonce"] = nonce
    if capability is not None:
        payload["session_capability"] = capability
    return client.post(ENDPOINT, json=payload)


# ---------------------------------------------------------------------------
# 1. The first request claims ownership and returns a capability
# ---------------------------------------------------------------------------


def test_the_first_request_claims_ownership_and_returns_a_capability(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client)

    assert response.status_code == 200
    capability = response.json()["session_capability"]
    assert capability is not None
    # The returned value is the derived one, not the nonce and not the digest.
    assert capability == derive_session_capability(NONCE, DERIVATION_KEY)
    assert capability != NONCE
    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash != capability
    assert len(attempt.active_session_id_hash) == 64
    assert db.commits == 1
    assert db.rollbacks == 0


def test_the_first_request_takes_the_row_lock_before_deciding(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)

    assert db.locked == [True]


def test_the_digest_is_never_returned_in_the_response(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash not in response.text
    assert "active_session_id_hash" not in response.text


# ---------------------------------------------------------------------------
# 2. The lost-response retry returns the identical capability
# ---------------------------------------------------------------------------


def test_a_same_nonce_retry_after_a_lost_response_returns_the_same_capability(api):
    """The failure this whole mechanism exists for.

    The first response is discarded without the browser ever reading it, which is
    exactly what a dropped connection produces. The retry carries the same nonce.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    first = post(client)
    lost_capability = first.json()["session_capability"]
    digest_after_claim = attempt.active_session_id_hash

    # The browser never saw ``lost_capability``; it retries with the same nonce.
    retry = post(client)

    assert retry.status_code == 200
    assert retry.json()["session_capability"] == lost_capability
    assert attempt.active_session_id_hash == digest_after_claim


def test_the_retry_does_not_write_another_digest_or_append_a_blocked_event(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    flushes_after_claim = db.flushes
    digest_after_claim = attempt.active_session_id_hash
    events_after_claim = list(db.events)

    post(client)

    assert db.flushes == flushes_after_claim
    assert attempt.active_session_id_hash == digest_after_claim
    # A legitimate retry is not a blocked takeover.
    assert db.events == events_after_claim
    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED not in [
        event.event_type for event in db.events
    ]


def test_the_retry_works_while_the_attempt_is_in_progress(api):
    """A mid-exam reconnect is the common case, not the exception."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    client, _ = api(attempt)

    first = post(client)
    retry = post(client)

    assert first.status_code == 200
    assert retry.status_code == 200
    assert retry.json()["session_capability"] == first.json()["session_capability"]


def test_a_browser_holding_the_capability_is_not_reissued_it(api):
    """Once the browser has the capability, ordinary calls do not repeat it."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    first = post(client)
    capability = first.json()["session_capability"]

    second = post(client, nonce=None, capability=capability, source="screen")

    assert second.status_code == 200
    assert second.json()["session_capability"] is None


# ---------------------------------------------------------------------------
# 3. A different browser is rejected
# ---------------------------------------------------------------------------


def test_a_different_nonce_is_rejected(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    digest_after_claim = attempt.active_session_id_hash

    intruder = post(client, nonce=OTHER_NONCE)

    assert intruder.status_code == 409
    assert attempt.active_session_id_hash == digest_after_claim
    assert intruder.json()["detail"]
    assert "session_capability" not in intruder.text


def test_a_different_nonce_is_recorded_as_a_blocked_takeover(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    post(client, nonce=OTHER_NONCE)

    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_a_request_with_no_nonce_and_no_capability_is_rejected_once_owned(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    response = post(client, nonce=None)

    assert response.status_code == 409


def test_a_malformed_capability_is_rejected_once_owned(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    response = post(client, nonce=OTHER_NONCE, capability="not-a-capability")

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# 4. A missing or invalid secret cannot create unrecoverable ownership
# ---------------------------------------------------------------------------


def test_a_missing_secret_cannot_claim_ownership(api):
    """No secret means no derivable capability, so no claim is made at all."""

    attempt = FakeAttempt()
    client, db = api(attempt, derivation_key=None)

    response = post(client)

    assert response.status_code == 500
    # Nothing was persisted, so the attempt is still unowned and still claimable.
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.commits == 0
    assert db.rollbacks == 1


def test_a_missing_secret_leaves_the_attempt_claimable_once_configured(api):
    attempt = FakeAttempt()
    client, _ = api(attempt, derivation_key=None)

    assert post(client).status_code == 500
    assert attempt.active_session_id_hash is None

    # The same deployment, now configured: the claim succeeds and is recoverable.
    client2, _ = api(attempt, derivation_key=DERIVATION_KEY)
    first = post(client2)
    assert first.status_code == 200
    capability = first.json()["session_capability"]
    assert post(client2).json()["session_capability"] == capability


def test_a_request_with_no_nonce_is_rejected_as_a_client_error(api):
    """A claim with no nonce could never be recovered, so it is refused.

    The missing value is the request's fault, not the deployment's, so the route
    answers 422 and the Frontend can fix it by sending a nonce.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, nonce=None)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.commits == 0
    assert db.rollbacks == 1


def test_a_malformed_nonce_is_rejected_as_a_client_error(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, nonce="not-a-nonce")

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.rollbacks == 1


def test_a_short_nonce_is_rejected_as_a_client_error(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, nonce="a1" * 31)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.rollbacks == 1


def test_an_uppercase_nonce_is_rejected_as_a_client_error(api):
    """The contract fixes lowercase hex, so uppercase is malformed, not accepted."""

    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, nonce="A1" * 32)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


def test_a_nonce_of_the_right_length_but_wrong_alphabet_is_rejected(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, nonce="zz" * 32)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


def test_a_nonce_failure_does_not_echo_the_nonce(api):
    """The 422 detail is fixed, so a malformed nonce cannot come back in the body."""

    attempt = FakeAttempt()
    client, _ = api(attempt)
    malformed = "not-a-nonce-abc123"

    response = post(client, nonce=malformed)

    assert response.status_code == 422
    assert malformed not in response.text
    assert "session_capability" not in response.text


def test_a_nonce_failure_leaves_the_attempt_claimable_by_a_corrected_request(api):
    """A 422 must not poison the row: the same attempt still accepts a good claim."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    assert post(client, nonce=None).status_code == 422
    assert attempt.active_session_id_hash is None

    good = post(client)
    assert good.status_code == 200
    assert good.json()["session_capability"] is not None
    assert attempt.active_session_id_hash is not None


# ---------------------------------------------------------------------------
# 5. The capability and the nonce are not echoed anywhere
# ---------------------------------------------------------------------------


def test_a_validation_error_does_not_echo_the_capability_or_the_nonce(api):
    """A 422 is generated by Pydantic; neither secret may appear in it."""

    attempt = FakeAttempt()
    client, _ = api(attempt)
    capability = derive_session_capability(NONCE, DERIVATION_KEY)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "not-a-source",
            "session_capability": capability,
            "bootstrap_nonce": NONCE,
        },
    )

    assert response.status_code == 422
    assert capability not in response.text
    assert NONCE not in response.text


def test_an_unknown_field_is_rejected_without_echoing_the_secrets(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)
    capability = derive_session_capability(NONCE, DERIVATION_KEY)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "webcam",
            "session_capability": capability,
            "bootstrap_nonce": NONCE,
            "active_session_id_hash": "f" * 64,
        },
    )

    assert response.status_code == 422
    assert capability not in response.text
    assert NONCE not in response.text


def test_a_refused_takeover_does_not_echo_the_capability_or_the_nonce(api):
    """A second browser presenting its own nonce and a wrong capability is refused.

    Presenting the *correct* capability is proof of ownership whatever nonce comes
    with it, so the intruder here supplies a capability that is not the owner's.
    """

    attempt = FakeAttempt()
    client, _ = api(attempt)

    capability = post(client).json()["session_capability"]
    wrong = derive_session_capability(OTHER_NONCE, DERIVATION_KEY)
    refused = post(client, nonce=OTHER_NONCE, capability=wrong)

    assert refused.status_code == 409
    assert capability not in refused.text
    assert wrong not in refused.text
    assert OTHER_NONCE not in refused.text


def test_the_derivation_secret_never_appears_in_a_response(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert DERIVATION_KEY not in response.text


def test_neither_service_module_logs_anything(api):
    """No logger exists in the ownership path, so nothing can be logged from it."""

    for module in (candidate_reentry, recording_interruption, recording_session):
        source = open(module.__file__, encoding="utf-8").read()
        assert "logger" not in source
        assert "logging" not in source


def test_the_request_model_redacts_both_secrets():
    from app.schemas.candidate_recording_session import CandidateRecordingSessionRequest

    capability = derive_session_capability(NONCE, DERIVATION_KEY)
    request = CandidateRecordingSessionRequest(
        token=TOKEN,
        session_id=SESSION_ID,
        source=RecordingSource.WEBCAM,
        session_capability=capability,
        bootstrap_nonce=NONCE,
    )

    assert capability not in repr(request)
    assert NONCE not in repr(request)
    assert TOKEN not in repr(request)
