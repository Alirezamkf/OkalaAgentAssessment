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
The browser generates its own capability, persists it in session-scoped storage,
and sends it on the first request. The Backend stores only its SHA-256 digest and
returns no capability at all. A retry carries the same persisted value, so it
matches the digest and is idempotent. A second browser holds a different value,
so it cannot match and is refused.

The regression this module now guards
-------------------------------------
An earlier design let the server derive the capability from a client-supplied
bootstrap nonce. A second browser that knew the owner's nonce could then get the
owner's capability re-derived for it and take over the attempt. That is exactly
what ``test_a_second_browser_with_its_own_capability_is_refused`` and
``test_a_nonce_like_extra_value_grants_no_authority`` pin down.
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
from app.services.session_capability import (
    CAPABILITY_BYTES,
    CAPABILITY_LENGTH,
    digest_session_capability,
)

ENDPOINT = "/api/v1/candidates/recording-session"
TOKEN = "T" * 43
SESSION_ID = "00000000-0000-0000-0000-000000000001"


def browser_capability() -> str:
    """A capability shaped exactly as the browser generates one.

    32 CSPRNG bytes as 43 URL-safe Base64 characters, which is what
    ``crypto.getRandomValues`` plus URL-safe Base64 without padding produces.
    The Backend has no generator, so the tests stand in for the browser.
    """

    import secrets

    value = secrets.token_urlsafe(CAPABILITY_BYTES)
    assert len(value) == CAPABILITY_LENGTH
    return value


# This browser's capability, and a second browser's own distinct one.
CAPABILITY = browser_capability()
OTHER_CAPABILITY = browser_capability()

# A 64-character lowercase hex value: the shape the removed bootstrap nonce had.
# It must carry no authority of any kind.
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


def post(client, *, capability=CAPABILITY, source="webcam", extra=None):
    """One browser request, shaped exactly as the contract expects."""

    payload = {"token": TOKEN, "session_id": SESSION_ID, "source": source}
    if capability is not None:
        payload["session_capability"] = capability
    if extra:
        payload.update(extra)
    return client.post(ENDPOINT, json=payload)


# ---------------------------------------------------------------------------
# 1. The first request claims ownership and returns no capability
# ---------------------------------------------------------------------------


def test_the_first_request_claims_ownership_and_returns_no_capability(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client)

    assert response.status_code == 200
    # The browser generated the capability, so the Backend returns nothing.
    assert response.json()["session_capability"] is None
    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash == digest_session_capability(CAPABILITY)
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


def test_the_capability_is_never_returned_in_the_response(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = post(client)

    assert CAPABILITY not in response.text


# ---------------------------------------------------------------------------
# 2. The retry after a lost response is safe
# ---------------------------------------------------------------------------


def test_a_retry_after_a_lost_response_succeeds_with_the_same_capability(api):
    """The failure this whole mechanism exists for.

    The first response is discarded without the browser ever reading it, which is
    exactly what a dropped connection produces. The browser still holds the
    capability it persisted before the first request, so it resends that value.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    first = post(client)
    assert first.status_code == 200
    digest_after_claim = attempt.active_session_id_hash

    retry = post(client)

    assert retry.status_code == 200
    assert retry.json()["session_capability"] is None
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


def test_a_retry_claims_an_attempt_whose_digest_was_never_persisted(api):
    """A retry claims an attempt that still has no digest.

    Scope, stated honestly: this simulates the post-rollback state by clearing
    the fake's digest directly. It does not drive a real transaction rollback --
    that needs a database, which these tests deliberately do not use. What it
    proves is the service's behaviour on an unowned row: a presented capability
    claims it. The rollback that produces that state is asserted separately, on
    the 422 path, where ``db.rollbacks`` is checked.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    assert post(client).status_code == 200
    # Stand in for a transaction that never committed: the row has no digest.
    attempt.active_session_id_hash = None

    second = post(client)

    assert second.status_code == 200
    assert attempt.active_session_id_hash == digest_session_capability(CAPABILITY)


def test_a_browser_holding_the_capability_is_not_reissued_it(api):
    """Ordinary calls never repeat the value, because it is never sent at all."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    second = post(client, source="screen")

    assert second.status_code == 200
    assert second.json()["session_capability"] is None


# ---------------------------------------------------------------------------
# 3. A different browser is rejected
# ---------------------------------------------------------------------------


def test_a_second_browser_with_its_own_capability_is_refused(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    digest_after_claim = attempt.active_session_id_hash

    intruder = post(client, capability=OTHER_CAPABILITY)

    assert intruder.status_code == 409
    assert attempt.active_session_id_hash == digest_after_claim
    assert intruder.json()["detail"]
    # The refusal carries no capability and no digest.
    assert "session_capability" not in intruder.text
    assert OTHER_CAPABILITY not in intruder.text
    assert digest_after_claim not in intruder.text


def test_a_second_browser_is_recorded_as_a_blocked_takeover(api):
    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    post(client, capability=OTHER_CAPABILITY)

    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_a_nonce_like_extra_value_grants_no_authority(api):
    """The exact CI regression: a nonce-shaped value must buy nothing.

    A second browser that also knew the owner's nonce could previously get the
    owner's capability re-derived for it, which is how the failing CI test got a
    200 where it expected a 409. The field does not exist any more, and the strict
    request model rejects it outright, so the attempt is untouched either way.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    digest_after_claim = attempt.active_session_id_hash

    intruder = post(
        client,
        capability=OTHER_CAPABILITY,
        extra={"bootstrap_nonce": NONCE_LIKE},
    )

    # The unknown field is refused by the parser, before the route runs at all.
    assert intruder.status_code == 422
    assert attempt.active_session_id_hash == digest_after_claim
    # Neither the owner's capability nor the persisted digest comes back. The
    # validation handler strips submitted values from every error, so the
    # nonce-shaped string sent in the unknown field is not echoed either: the
    # field is rejected, and its value is removed from the response.
    assert "session_capability" not in intruder.text
    assert CAPABILITY not in intruder.text
    assert digest_after_claim not in intruder.text


def test_a_nonce_like_value_presented_as_the_capability_is_refused(api):
    """A nonce-shaped value in the capability slot is malformed, not authority."""

    attempt = FakeAttempt()
    client, db = api(attempt)

    post(client)
    digest_after_claim = attempt.active_session_id_hash

    intruder = post(client, capability=NONCE_LIKE)

    assert intruder.status_code == 409
    assert attempt.active_session_id_hash == digest_after_claim


def test_a_request_with_no_capability_is_rejected_once_owned(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    response = post(client, capability=None)

    assert response.status_code == 409


def test_a_malformed_capability_is_rejected_once_owned(api):
    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    response = post(client, capability="not-a-capability")

    assert response.status_code == 409


# ---------------------------------------------------------------------------
# 4. A claim without a usable capability is a client error, not a server fault
# ---------------------------------------------------------------------------


def test_a_request_with_no_capability_is_rejected_as_a_client_error(api):
    """An unowned attempt cannot be claimed without the browser's capability.

    The missing value is the request's fault, so the route answers 422 and the
    Frontend can fix it by generating a capability and resending.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, capability=None)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.commits == 0
    assert db.rollbacks == 1


@pytest.mark.parametrize(
    "value",
    ["not-a-capability", "a1" * 32, "x" * 44, "!" * 43, "a" * 42],
)
def test_a_malformed_capability_cannot_claim_an_unowned_attempt(api, value):
    attempt = FakeAttempt()
    client, db = api(attempt)

    response = post(client, capability=value)

    assert response.status_code == 422
    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.rollbacks == 1


def test_a_capability_failure_does_not_echo_the_capability(api):
    """The 422 detail is fixed, so a malformed value cannot come back in the body."""

    attempt = FakeAttempt()
    client, _ = api(attempt)
    malformed = "not-a-capability-abc123"

    response = post(client, capability=malformed)

    assert response.status_code == 422
    assert malformed not in response.text
    assert "session_capability" not in response.text


def test_a_capability_failure_leaves_the_attempt_claimable_by_a_corrected_request(api):
    """A 422 must not poison the row: the same attempt still accepts a good claim."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    assert post(client, capability=None).status_code == 422
    assert attempt.active_session_id_hash is None

    good = post(client)
    assert good.status_code == 200
    assert attempt.active_session_id_hash is not None


# ---------------------------------------------------------------------------
# 5. The capability is not echoed anywhere
# ---------------------------------------------------------------------------


def test_a_validation_error_does_not_echo_the_capability(api):
    """A 422 is generated by Pydantic; the credential may not appear in it."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "not-a-source",
            "session_capability": CAPABILITY,
        },
    )

    assert response.status_code == 422
    assert CAPABILITY not in response.text


def test_an_unknown_field_is_rejected_without_echoing_the_capability(api):
    """A smuggled field is refused and the real capability is not echoed."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "webcam",
            "session_capability": CAPABILITY,
            "active_session_id_hash": "f" * 64,
        },
    )

    assert response.status_code == 422
    assert CAPABILITY not in response.text


def test_a_capability_sent_under_the_wrong_field_name_is_not_echoed(api):
    """The leak this handler exists for.

    A client that writes ``capability`` instead of ``session_capability`` sends
    its live credential under an unknown field name. Pydantic's ``extra_forbidden``
    error carries the offending value in ``input``, and FastAPI's default handler
    copies that straight into the 422 body -- which is exactly the surface error
    trackers and analytics capture. The value must not come back, while the error
    type and location still tell the client what to fix.
    """

    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "webcam",
            "capability": CAPABILITY,
        },
    )

    assert response.status_code == 422
    # The credential does not come back, in any form.
    assert CAPABILITY not in response.text
    assert digest_session_capability(CAPABILITY) not in response.text
    # Nothing was claimed: the request never reached the route body.
    assert attempt.active_session_id_hash is None

    # The error still says what was wrong and where, which is what the client
    # needs in order to correct the field name.
    detail = response.json()["detail"]
    assert detail[0]["type"] == "extra_forbidden"
    assert detail[0]["loc"] == ["body", "capability"]
    assert "input" not in detail[0]


def test_a_capability_sent_as_the_session_id_is_not_echoed(api):
    """The leak that survives a field-name-only rule.

    A capability pasted into ``session_id`` does not fail as an unknown field; it
    fails ``uuid_parsing``, a different error type carrying the same ``input``
    key. Stripping ``input`` only from ``extra_forbidden`` would leave this path
    open, so the rule is applied to every error type.
    """

    attempt = FakeAttempt()
    client, db = api(attempt)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": CAPABILITY,
            "source": "webcam",
            "session_capability": CAPABILITY,
        },
    )

    assert response.status_code == 422
    # Neither the credential nor its digest comes back, in any form.
    assert CAPABILITY not in response.text
    assert digest_session_capability(CAPABILITY) not in response.text

    # The failure is still diagnosable: type and location survive.
    detail = response.json()["detail"]
    assert detail[0]["type"] == "uuid_parsing"
    assert detail[0]["loc"] == ["body", "session_id"]
    assert "input" not in detail[0]

    # Nothing was claimed and nothing was written: the request never reached
    # the route body, so the attempt is still unowned and no transaction ran.
    assert attempt.active_session_id_hash is None
    assert db.commits == 0
    assert db.rollbacks == 0


def test_a_capability_sent_under_another_wrong_field_name_is_not_echoed(api):
    """The same rule for a second plausible mistake, not just the reported one."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    response = client.post(
        ENDPOINT,
        json={
            "token": TOKEN,
            "session_id": SESSION_ID,
            "source": "webcam",
            "session_capability": CAPABILITY,
            "session_token": CAPABILITY,
        },
    )

    assert response.status_code == 422
    assert CAPABILITY not in response.text
    assert attempt.active_session_id_hash is None


def test_a_refused_takeover_does_not_echo_the_capability(api):
    """A second browser presenting its own capability is refused without a leak."""

    attempt = FakeAttempt()
    client, _ = api(attempt)

    post(client)
    refused = post(client, capability=OTHER_CAPABILITY)

    assert refused.status_code == 409
    assert CAPABILITY not in refused.text
    assert OTHER_CAPABILITY not in refused.text


def test_no_service_module_logs_anything(api):
    """No logger exists in the ownership path, so nothing can be logged from it."""

    for module in (candidate_reentry, recording_interruption, recording_session):
        source = open(module.__file__, encoding="utf-8").read()
        assert "logger" not in source
        assert "logging" not in source


def test_the_request_model_redacts_the_capability():
    from app.schemas.candidate_recording_session import CandidateRecordingSessionRequest

    request = CandidateRecordingSessionRequest(
        token=TOKEN,
        session_id=SESSION_ID,
        source=RecordingSource.WEBCAM,
        session_capability=CAPABILITY,
    )

    assert CAPABILITY not in repr(request)
    assert TOKEN not in repr(request)
