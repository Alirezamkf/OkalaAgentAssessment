"""Issue #144 database-free tests: session capability and re-entry ownership.

Every test here runs without a database. There is no engine, no session, no
in-memory SQLite, and no migration: the session is a fake that records what the
service asked of it, and the attempt is a plain object with the same attributes
the ORM model exposes. That is deliberate, because Issue #144's constraints
forbid any database connection or database-backed test for this work.

What these tests can and cannot prove:

* They prove the decision logic: who is admitted, who is refused, what is
  persisted, what is never persisted, and what is never written.
* They cannot prove that ``SELECT ... FOR UPDATE`` actually serializes two
  workers. That is a property of the database, and it is asserted here only as
  "the service asked for the lock before deciding", which is the part the
  service owns.
"""

import os
import re
from datetime import datetime, timedelta, timezone

import pytest

# Importing ``app.schemas`` reaches ``app.core.config``, which refuses to load
# without a DATABASE_URL. A value is supplied so the schema models can be
# imported; it is never used to open a connection, and no engine, session,
# migration, or query is created anywhere in this module.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus
from app.models.attempt_event import AttemptEventType
from app.services import candidate_reentry, session_capability
from app.services.candidate_reentry import (
    AttemptNotEligibleForReentryError,
    AttemptNotEligibleForSessionError,
    SessionBootstrapNonceError,
    SessionBootstrapUnavailableError,
    SessionCapabilityRejectedError,
    SessionClaimedError,
    SessionOwnershipOutcome,
    establish_session,
    recover_session_capability,
    reenter_session,
    release_session,
)

NOW = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
DEADLINE = NOW + timedelta(minutes=20)


# ---------------------------------------------------------------------------
# Fakes: a session that records calls, and an attempt with the model's fields
# ---------------------------------------------------------------------------


class FakeAttempt:
    """The subset of ``AssessmentAttempt`` this service reads and writes."""

    def __init__(
        self,
        *,
        attempt_id=7,
        status=AttemptStatus.NOT_STARTED,
        deadline_at=DEADLINE,
        active_session_id_hash=None,
        started_at=None,
        current_question_position=None,
    ):
        self.id = attempt_id
        self.status = status
        self.deadline_at = deadline_at
        self.active_session_id_hash = active_session_id_hash
        self.started_at = started_at
        self.current_question_position = current_question_position


class FakeSession:
    """A stand-in for ``Session`` that records what the service asked of it.

    ``scalar`` returns the configured attempt and records whether the statement
    asked for a row lock, so the lock-before-decide ordering is observable
    without a database. ``add`` records appended events. ``flush`` counts writes.
    """

    def __init__(self, attempt=None):
        self.attempt = attempt
        self.added = []
        self.flushes = 0
        self.locked = []
        self.commits = 0
        self.rollbacks = 0

    def scalar(self, statement):
        text = str(statement)
        self.locked.append("FOR UPDATE" in text.upper())
        return self.attempt

    def add(self, obj):
        self.added.append(obj)

    def flush(self):
        self.flushes += 1

    def commit(self):  # pragma: no cover - asserted never to be called
        self.commits += 1

    def rollback(self):  # pragma: no cover - asserted never to be called
        self.rollbacks += 1

    @property
    def events(self):
        return [obj for obj in self.added if hasattr(obj, "event_type")]


def owned_attempt(capability, **kwargs):
    """An attempt already owned by ``capability``."""

    return FakeAttempt(
        active_session_id_hash=session_capability.digest_session_capability(capability),
        **kwargs,
    )


# ---------------------------------------------------------------------------
# 1. Capability generation and digesting
# ---------------------------------------------------------------------------


def test_a_generated_capability_is_unpredictable_and_well_formed():
    first = session_capability.generate_session_capability()
    second = session_capability.generate_session_capability()

    assert first != second
    assert len(first) == session_capability.CAPABILITY_LENGTH
    assert session_capability.is_well_formed_capability(first)
    assert session_capability.is_well_formed_capability(second)


def test_a_capability_is_never_derived_from_the_attempt():
    """The generator takes no input, so it cannot be a function of the attempt."""

    import inspect

    signature = inspect.signature(session_capability.generate_session_capability)

    assert list(signature.parameters) == []
    # 200 draws are distinct, which is what an unseeded CSPRNG produces and a
    # counter or clock-derived value would not.
    capabilities = {
        session_capability.generate_session_capability() for _ in range(200)
    }
    assert len(capabilities) == 200


def test_the_digest_is_the_sha256_of_the_capability():
    import hashlib

    capability = session_capability.generate_session_capability()

    digest = session_capability.digest_session_capability(capability)

    assert digest == hashlib.sha256(capability.encode("utf-8")).hexdigest()
    assert len(digest) == session_capability.DIGEST_LENGTH
    assert session_capability.is_well_formed_digest(digest)


def test_the_digest_does_not_contain_the_capability():
    capability = session_capability.generate_session_capability()

    digest = session_capability.digest_session_capability(capability)

    assert capability not in digest
    assert digest != capability


def test_a_malformed_capability_cannot_be_digested():
    for value in ("", "short", "x" * 43, "!" * 43, None, 12345):
        if isinstance(value, str) and session_capability.is_well_formed_capability(value):
            continue
        with pytest.raises(ValueError):
            session_capability.digest_session_capability(value)


@pytest.mark.parametrize(
    "value",
    ["", "short", "x" * 44, "!" * 43, "a" * 42, None, 12345, b"bytes"],
)
def test_malformed_capabilities_are_recognized(value):
    assert session_capability.is_well_formed_capability(value) is False


def test_a_malformed_digest_is_recognized():
    for value in ("", "abc", "Z" * 64, "a" * 63, None, 12345):
        assert session_capability.is_well_formed_digest(value) is False


# ---------------------------------------------------------------------------
# 2. Digest comparison
# ---------------------------------------------------------------------------


def test_the_same_capability_matches_its_digest():
    capability = session_capability.generate_session_capability()
    digest = session_capability.digest_session_capability(capability)

    assert session_capability.capability_matches_digest(capability, digest) is True


def test_a_different_capability_does_not_match():
    capability = session_capability.generate_session_capability()
    other = session_capability.generate_session_capability()
    digest = session_capability.digest_session_capability(capability)

    assert session_capability.capability_matches_digest(other, digest) is False


def test_comparison_fails_closed_on_every_unusable_input():
    capability = session_capability.generate_session_capability()
    digest = session_capability.digest_session_capability(capability)

    assert session_capability.capability_matches_digest(capability, None) is False
    assert session_capability.capability_matches_digest("", digest) is False
    assert session_capability.capability_matches_digest(capability, "corrupt") is False
    assert session_capability.capability_matches_digest(None, digest) is False


def test_comparison_uses_a_constant_time_primitive():
    """``compare_digest`` is used, not ``==``, so timing cannot narrow a guess."""

    source = open(session_capability.__file__, encoding="utf-8").read()

    assert "compare_digest" in source
    assert not re.search(r"capability\s*==\s*stored_digest", source)


# ---------------------------------------------------------------------------
# 3. Expiry follows the attempt deadline, not a second clock
# ---------------------------------------------------------------------------


def test_a_deadline_in_the_future_is_not_expired():
    assert session_capability.is_capability_expired(DEADLINE, NOW) is False


def test_a_reached_deadline_is_expired():
    assert session_capability.is_capability_expired(NOW, NOW) is True
    assert session_capability.is_capability_expired(NOW - timedelta(seconds=1), NOW) is True


def test_a_missing_deadline_is_treated_as_expired():
    assert session_capability.is_capability_expired(None, NOW) is True


def test_a_naive_deadline_is_read_as_utc():
    naive = DEADLINE.replace(tzinfo=None)

    assert session_capability.is_capability_expired(naive, NOW) is False


# ---------------------------------------------------------------------------
# 4. Initial handoff: the first browser is given the capability
# ---------------------------------------------------------------------------


def test_the_first_call_claims_an_unowned_attempt_and_returns_the_capability():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert claim.digest_persisted is True
    assert claim.capability is not None
    assert session_capability.is_well_formed_capability(claim.capability)


def test_only_the_digest_is_persisted_never_the_capability():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert attempt.active_session_id_hash is not None
    assert attempt.active_session_id_hash != claim.capability
    assert attempt.active_session_id_hash == (
        session_capability.digest_session_capability(claim.capability)
    )
    assert attempt.active_session_id_hash not in claim.capability


def test_the_handoff_is_available_before_the_attempt_starts():
    """Recording initialization happens while the attempt is still Not Started."""

    attempt = FakeAttempt(status=AttemptStatus.NOT_STARTED)
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert attempt.status is AttemptStatus.NOT_STARTED


def test_the_handoff_is_available_while_the_attempt_is_in_progress():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED


def test_the_handoff_takes_the_row_lock_before_deciding():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert db.locked == [True]


def test_the_handoff_does_not_commit_or_roll_back():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert db.commits == 0
    assert db.rollbacks == 0


# ---------------------------------------------------------------------------
# 5. Both recording sources share one capability
# ---------------------------------------------------------------------------


def test_the_webcam_and_screen_initializations_share_one_capability():
    """The second source presents the capability the first source was given."""

    attempt = FakeAttempt()
    db = FakeSession(attempt)

    webcam = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    screen = establish_session(
        db,
        attempt.id,
        webcam.capability,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert webcam.outcome is SessionOwnershipOutcome.CLAIMED
    assert screen.outcome is SessionOwnershipOutcome.REENTERED
    # The capability is handed over once; the second call does not repeat it.
    assert screen.capability is None
    assert screen.digest_persisted is False
    assert attempt.active_session_id_hash == (
        session_capability.digest_session_capability(webcam.capability)
    )


def test_the_second_source_without_the_capability_is_refused():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            None,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )


# ---------------------------------------------------------------------------
# 6. Idempotency and takeover refusal
# ---------------------------------------------------------------------------


def test_a_repeated_request_from_the_same_browser_is_idempotent():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    digest_after_claim = attempt.active_session_id_hash
    flushes_after_claim = db.flushes

    again = establish_session(
        db,
        attempt.id,
        claim.capability,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert again.outcome is SessionOwnershipOutcome.REENTERED
    assert again.capability is None
    assert attempt.active_session_id_hash == digest_after_claim
    assert db.flushes == flushes_after_claim


def test_a_different_browser_cannot_take_over_by_supplying_another_capability():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    original_digest = attempt.active_session_id_hash
    intruder = session_capability.generate_session_capability()

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            intruder,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )

    assert attempt.active_session_id_hash == original_digest
    assert attempt.active_session_id_hash != (
        session_capability.digest_session_capability(intruder)
    )
    assert claim.capability is not None


def test_a_blocked_takeover_is_recorded_as_a_concurrent_session_event():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    intruder = session_capability.generate_session_capability()

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            intruder,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )

    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_a_missing_capability_is_refused_once_the_attempt_is_owned():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            None,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )


def test_a_malformed_capability_is_refused_once_the_attempt_is_owned():
    attempt = FakeAttempt()
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            "not-a-real-capability",
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )


def test_a_corrupt_persisted_digest_fails_closed():
    attempt = FakeAttempt(active_session_id_hash="corrupt")
    db = FakeSession(attempt)

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            None,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )


# ---------------------------------------------------------------------------
# 7. Re-entry rules
# ---------------------------------------------------------------------------


def test_the_owning_browser_can_re_enter():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    claim = reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.REENTERED
    assert claim.capability is None
    assert claim.digest_persisted is False


def test_re_entry_records_the_reentered_event():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert [event.event_type for event in db.events] == [AttemptEventType.REENTERED]


def test_re_entry_does_not_reset_the_clock_or_the_position():
    capability = session_capability.generate_session_capability()
    started = NOW - timedelta(minutes=5)
    attempt = owned_attempt(
        capability,
        status=AttemptStatus.IN_PROGRESS,
        started_at=started,
        current_question_position=3,
    )
    db = FakeSession(attempt)

    reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert attempt.started_at == started
    assert attempt.deadline_at == DEADLINE
    assert attempt.current_question_position == 3
    assert attempt.status is AttemptStatus.IN_PROGRESS


def test_re_entry_does_not_write_a_new_digest():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    digest_before = attempt.active_session_id_hash
    db = FakeSession(attempt)

    reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert attempt.active_session_id_hash == digest_before
    assert db.flushes == 0


def test_a_different_capability_is_refused_on_re_entry():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    with pytest.raises(SessionClaimedError):
        reenter_session(
            db,
            attempt.id,
            session_capability.generate_session_capability(),
            now_fn=lambda: NOW,
        )

    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_a_missing_capability_is_refused_on_re_entry():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    with pytest.raises(SessionClaimedError):
        reenter_session(db, attempt.id, None, now_fn=lambda: NOW)


def test_a_malformed_capability_is_refused_on_re_entry():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    with pytest.raises(SessionClaimedError):
        reenter_session(db, attempt.id, "x" * 10, now_fn=lambda: NOW)


def test_re_entry_never_adopts_an_unowned_attempt():
    """The first browser to reconnect must not take over a live assessment."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS, active_session_id_hash=None)
    db = FakeSession(attempt)
    offered = session_capability.generate_session_capability()

    with pytest.raises(SessionCapabilityRejectedError):
        reenter_session(db, attempt.id, offered, now_fn=lambda: NOW)

    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_every_non_in_progress_status_is_refused_on_re_entry(status):
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=status)
    db = FakeSession(attempt)

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)


def test_an_expired_deadline_is_refused_on_re_entry():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(
        capability,
        status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW - timedelta(seconds=1),
    )
    db = FakeSession(attempt)

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)


def test_exactly_the_deadline_instant_is_refused():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(
        capability, status=AttemptStatus.IN_PROGRESS, deadline_at=NOW
    )
    db = FakeSession(attempt)

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)


def test_a_missing_attempt_is_refused_on_re_entry():
    db = FakeSession(None)

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, 404, "x" * 43, now_fn=lambda: NOW)


def test_a_closed_invitation_window_does_not_block_re_entry():
    """The attempt deadline is the authority, not the invitation link window.

    The service is given no invitation at all, so a closed link window cannot
    reach it: eligibility is decided from the attempt's own status and deadline.
    """

    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    claim = reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert claim.outcome is SessionOwnershipOutcome.REENTERED


# ---------------------------------------------------------------------------
# 8. Release is the only way ownership is cleared
# ---------------------------------------------------------------------------


def test_release_clears_the_digest():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    outcome = release_session(db, attempt.id, now_fn=lambda: NOW)

    assert outcome is SessionOwnershipOutcome.RELEASED
    assert attempt.active_session_id_hash is None


def test_release_of_an_unowned_attempt_is_a_no_op():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    outcome = release_session(db, attempt.id, now_fn=lambda: NOW)

    assert outcome is SessionOwnershipOutcome.ALREADY_RELEASED
    assert db.flushes == 0


def test_a_refused_re_entry_does_not_clear_the_capability():
    """Network loss and failed retries must never release ownership."""

    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    digest_before = attempt.active_session_id_hash
    db = FakeSession(attempt)

    with pytest.raises(SessionClaimedError):
        reenter_session(db, attempt.id, None, now_fn=lambda: NOW)

    assert attempt.active_session_id_hash == digest_before


def test_an_ineligible_attempt_keeps_its_capability():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(
        capability,
        status=AttemptStatus.IN_PROGRESS,
        deadline_at=NOW - timedelta(minutes=1),
    )
    digest_before = attempt.active_session_id_hash
    db = FakeSession(attempt)

    with pytest.raises(AttemptNotEligibleForReentryError):
        reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)

    assert attempt.active_session_id_hash == digest_before


# ---------------------------------------------------------------------------
# 9. No leakage
# ---------------------------------------------------------------------------


def test_the_claim_repr_redacts_the_capability():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.capability not in repr(claim)
    assert "redacted" in repr(claim)


def test_the_request_and_response_models_redact_the_capability():
    from app.schemas.candidate_recording_session import (
        CandidateRecordingRecoveryState,
        CandidateRecordingSessionRequest,
        CandidateRecordingSessionResponse,
    )
    from app.schemas.recording_session import RecordingSource

    capability = session_capability.generate_session_capability()

    request = CandidateRecordingSessionRequest(
        token="t" * 43,
        session_id="00000000-0000-0000-0000-000000000001",
        source=RecordingSource.WEBCAM,
        session_capability=capability,
    )
    response = CandidateRecordingSessionResponse(
        session_id="00000000-0000-0000-0000-000000000001",
        sources=(),
        recovery=CandidateRecordingRecoveryState(
            paused=False, open_sources=(), deadline_at=None, remaining_seconds=0
        ),
        session_capability=capability,
    )

    assert capability not in repr(request)
    assert capability not in repr(response)
    # The invitation token is redacted too, as Issue #109 established.
    assert "t" * 43 not in repr(request)


def test_the_persisted_digest_is_never_returned_in_a_response():
    from app.schemas.candidate_recording_session import (
        CandidateRecordingRecoveryState,
        CandidateRecordingSessionResponse,
    )

    capability = session_capability.generate_session_capability()
    digest = session_capability.digest_session_capability(capability)

    response = CandidateRecordingSessionResponse(
        session_id="00000000-0000-0000-0000-000000000001",
        sources=(),
        recovery=CandidateRecordingRecoveryState(
            paused=False, open_sources=(), deadline_at=None, remaining_seconds=0
        ),
        session_capability=capability,
    )

    payload = response.model_dump()
    assert "active_session_id_hash" not in payload
    assert digest not in str(payload)


def test_no_event_metadata_carries_a_capability_or_digest():
    capability = session_capability.generate_session_capability()
    attempt = owned_attempt(capability, status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)

    reenter_session(db, attempt.id, capability, now_fn=lambda: NOW)
    with pytest.raises(SessionClaimedError):
        reenter_session(db, attempt.id, None, now_fn=lambda: NOW)

    for event in db.events:
        assert event.event_metadata == {}
        assert capability not in str(event.event_metadata)


def test_the_service_never_logs_the_capability():
    source = open(candidate_reentry.__file__, encoding="utf-8").read()

    assert "logger" not in source
    assert "logging" not in source


def test_the_service_takes_no_transaction_ownership():
    import ast

    tree = ast.parse(open(candidate_reentry.__file__, encoding="utf-8").read())
    forbidden = {"commit", "rollback", "begin"}

    called = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in forbidden
    }

    assert called == set()


# ---------------------------------------------------------------------------
# 10. The two entry points stay distinct
# ---------------------------------------------------------------------------


def test_no_service_function_mints_a_random_capability():
    """Every capability is derived, so none is unrecoverable.

    The minted path was removed on purpose: a random capability cannot be
    re-derived, so a claim made with one could not survive a lost response.
    """

    import ast

    tree = ast.parse(open(candidate_reentry.__file__, encoding="utf-8").read())

    minters = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and "generate_session_capability" in ast.dump(node)
    ]

    assert minters == []


def test_only_the_initial_handoff_and_the_recovery_derive_a_capability():
    """Derivation happens on the claim and on the lost-response retry, nowhere else."""

    import ast

    tree = ast.parse(open(candidate_reentry.__file__, encoding="utf-8").read())

    derivers = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and "derive_session_capability" in ast.dump(node)
    ]

    assert derivers == ["establish_session", "recover_session_capability"]


def test_the_event_types_are_the_existing_ones():
    """Issue #144 adds no event type; both values already existed."""

    assert AttemptEventType.REENTERED.value == "Reentered"
    assert AttemptEventType.CONCURRENT_SESSION_BLOCKED.value == "ConcurrentSessionBlocked"


# ---------------------------------------------------------------------------
# 11. Lost initial response: the retry is safe and the takeover is not
# ---------------------------------------------------------------------------

DERIVATION_KEY = "k" * 48
OTHER_KEY = "z" * 48
NONCE = "a1" * 32
OTHER_NONCE = "b2" * 32


def test_a_bootstrap_nonce_is_recognized_only_in_its_own_shape():
    assert session_capability.is_well_formed_bootstrap_nonce(NONCE) is True
    for value in ("", "a1" * 31, "a1" * 33, "A1" * 32, "g" * 64, None, 12345, b"x"):
        assert session_capability.is_well_formed_bootstrap_nonce(value) is False


def test_a_nonce_is_not_a_capability_and_a_capability_is_not_a_nonce():
    """The two shapes are disjoint, so neither can be passed off as the other."""

    capability = session_capability.generate_session_capability()

    assert session_capability.is_well_formed_bootstrap_nonce(capability) is False
    assert session_capability.is_well_formed_capability(NONCE) is False


def test_derivation_is_deterministic_and_well_formed():
    first = session_capability.derive_session_capability(NONCE, DERIVATION_KEY)
    second = session_capability.derive_session_capability(NONCE, DERIVATION_KEY)

    assert first == second
    assert len(first) == session_capability.CAPABILITY_LENGTH
    assert session_capability.is_well_formed_capability(first)


def test_derivation_depends_on_the_key_and_on_the_nonce():
    base = session_capability.derive_session_capability(NONCE, DERIVATION_KEY)

    assert session_capability.derive_session_capability(NONCE, OTHER_KEY) != base
    assert session_capability.derive_session_capability(OTHER_NONCE, DERIVATION_KEY) != base


def test_derivation_refuses_a_malformed_nonce_or_an_empty_key():
    with pytest.raises(ValueError):
        session_capability.derive_session_capability("short", DERIVATION_KEY)
    with pytest.raises(ValueError):
        session_capability.derive_session_capability(NONCE, "")


def test_the_derived_capability_is_never_the_nonce_or_its_digest():
    capability = session_capability.derive_session_capability(NONCE, DERIVATION_KEY)

    assert capability != NONCE
    assert NONCE not in capability


def test_a_claim_with_a_nonce_persists_only_the_derived_digest():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert claim.capability == session_capability.derive_session_capability(
        NONCE, DERIVATION_KEY
    )
    assert attempt.active_session_id_hash == (
        session_capability.digest_session_capability(claim.capability)
    )
    # The nonce is not stored anywhere on the attempt, and the raw capability is
    # not stored either: only the digest is.
    assert attempt.active_session_id_hash != NONCE
    assert attempt.active_session_id_hash != claim.capability


def test_a_claim_without_a_key_is_refused_and_creates_no_ownership():
    """No minted fallback: an unrecoverable claim must never be made.

    A random capability cannot be re-derived, so persisting one would leave the
    attempt owned by a browser that could never prove it after a lost response.
    The refusal happens before the write, so the attempt stays unowned and a later,
    correctly configured claim can still take it.
    """

    attempt = FakeAttempt()
    db = FakeSession(attempt)

    with pytest.raises(SessionBootstrapUnavailableError):
        establish_session(
            db, attempt.id, None, bootstrap_nonce=NONCE, now_fn=lambda: NOW
        )

    assert attempt.active_session_id_hash is None
    assert db.flushes == 0
    assert db.events == []


def test_a_claim_without_a_nonce_is_refused_as_a_client_error():
    """A claim with no nonce could never be recovered, so it is refused.

    The missing value is the caller's fault, so it raises the client-error type
    rather than the server-configuration one.
    """

    attempt = FakeAttempt()
    db = FakeSession(attempt)

    with pytest.raises(SessionBootstrapNonceError):
        establish_session(
            db, attempt.id, None, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
        )

    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


def test_a_refused_claim_leaves_the_attempt_claimable_once_configured():
    """The refusal must not poison the row: a good claim still succeeds."""

    attempt = FakeAttempt()
    db = FakeSession(attempt)

    with pytest.raises(SessionBootstrapUnavailableError):
        establish_session(
            db, attempt.id, None, bootstrap_nonce=NONCE, now_fn=lambda: NOW
        )

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert attempt.active_session_id_hash == (
        session_capability.digest_session_capability(claim.capability)
    )


def test_a_claim_with_a_malformed_nonce_is_refused_without_writing():
    attempt = FakeAttempt()
    db = FakeSession(attempt)

    with pytest.raises(SessionBootstrapNonceError):
        establish_session(
            db,
            attempt.id,
            None,
            bootstrap_nonce="not-a-nonce",
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )

    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


def test_the_lost_response_retry_recovers_the_same_capability_without_writing():
    """The exact failure this exists for: digest persisted, response lost."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    first = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    digest_after_claim = attempt.active_session_id_hash
    flushes_after_claim = db.flushes

    # The browser never saw ``first.capability``. It retries with the same nonce.
    retry = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert retry.outcome is SessionOwnershipOutcome.REENTERED
    assert retry.capability == first.capability
    assert retry.digest_persisted is False
    assert attempt.active_session_id_hash == digest_after_claim
    assert db.flushes == flushes_after_claim
    # A legitimate retry is not a blocked takeover.
    assert db.events == []


def test_the_lost_response_retry_works_through_the_recovery_entry_point():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    first = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    flushes_after_claim = db.flushes

    retry = recover_session_capability(
        db, attempt.id, NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
    )

    assert retry.capability == first.capability
    assert retry.digest_persisted is False
    assert db.flushes == flushes_after_claim
    assert [event.event_type for event in db.events] == [AttemptEventType.REENTERED]


def test_another_browser_cannot_claim_the_attempt_with_its_own_nonce():
    """The nonce is not authority: a second browser's nonce does not match."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    original_digest = attempt.active_session_id_hash

    with pytest.raises(SessionClaimedError):
        establish_session(
            db,
            attempt.id,
            None,
            bootstrap_nonce=OTHER_NONCE,
            derivation_key=DERIVATION_KEY,
            now_fn=lambda: NOW,
        )

    assert attempt.active_session_id_hash == original_digest
    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_another_browser_cannot_recover_the_capability_with_its_own_nonce():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    original_digest = attempt.active_session_id_hash

    with pytest.raises(SessionClaimedError):
        recover_session_capability(
            db, attempt.id, OTHER_NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
        )

    assert attempt.active_session_id_hash == original_digest
    assert [event.event_type for event in db.events] == [
        AttemptEventType.CONCURRENT_SESSION_BLOCKED
    ]


def test_a_wrong_derivation_key_cannot_recover_the_capability():
    """A key leak is the only thing that would make a nonce dangerous."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    with pytest.raises(SessionClaimedError):
        recover_session_capability(
            db, attempt.id, NONCE, derivation_key=OTHER_KEY, now_fn=lambda: NOW
        )


def test_recovery_never_claims_an_unowned_attempt():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS, active_session_id_hash=None)
    db = FakeSession(attempt)

    with pytest.raises(SessionCapabilityRejectedError):
        recover_session_capability(
            db, attempt.id, NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
        )

    assert attempt.active_session_id_hash is None
    assert db.flushes == 0


def test_recovery_refuses_a_missing_or_malformed_nonce():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    for value in (None, "", "short", "z" * 64):
        with pytest.raises(SessionCapabilityRejectedError):
            recover_session_capability(
                db, attempt.id, value, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
            )


def test_recovery_without_a_configured_key_is_an_operational_error():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    digest_before = attempt.active_session_id_hash

    with pytest.raises(SessionBootstrapUnavailableError):
        recover_session_capability(db, attempt.id, NONCE, derivation_key=None, now_fn=lambda: NOW)

    assert attempt.active_session_id_hash == digest_before


@pytest.mark.parametrize(
    "status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_recovery_is_refused_when_the_attempt_is_not_in_progress(status):
    # Seeded directly: ``establish_session`` itself refuses a terminal attempt, so
    # the row has to be built the way a real terminal attempt would look.
    attempt = FakeAttempt(
        status=status,
        active_session_id_hash=session_capability.digest_session_capability(
            session_capability.derive_session_capability(NONCE, DERIVATION_KEY)
        ),
    )
    db = FakeSession(attempt)

    with pytest.raises(AttemptNotEligibleForReentryError):
        recover_session_capability(
            db, attempt.id, NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
        )


def test_recovery_is_refused_past_the_deadline():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    attempt.deadline_at = NOW - timedelta(seconds=1)

    with pytest.raises(AttemptNotEligibleForReentryError):
        recover_session_capability(
            db, attempt.id, NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
        )


def test_every_claim_is_derived_so_every_claim_is_recoverable():
    """There is no minted path left, so no claim can be unrecoverable."""

    attempt = FakeAttempt()
    db = FakeSession(attempt)

    claim = establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    assert claim.outcome is SessionOwnershipOutcome.CLAIMED
    assert claim.capability == session_capability.derive_session_capability(
        NONCE, DERIVATION_KEY
    )


def test_a_claim_made_with_a_key_cannot_be_recovered_with_another_key():
    """Recoverability is bound to the key, so a key change fails closed."""

    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )

    with pytest.raises(SessionClaimedError):
        recover_session_capability(
            db, attempt.id, NONCE, derivation_key=OTHER_KEY, now_fn=lambda: NOW
        )


def test_the_nonce_is_redacted_from_the_request_repr():
    from app.schemas.candidate_recording_session import CandidateRecordingSessionRequest
    from app.schemas.recording_session import RecordingSource

    request = CandidateRecordingSessionRequest(
        token="t" * 43,
        session_id="00000000-0000-0000-0000-000000000001",
        source=RecordingSource.WEBCAM,
        bootstrap_nonce=NONCE,
    )

    assert NONCE not in repr(request)


def test_the_derivation_key_is_never_written_to_the_attempt_or_an_event():
    attempt = FakeAttempt(status=AttemptStatus.IN_PROGRESS)
    db = FakeSession(attempt)
    establish_session(
        db,
        attempt.id,
        None,
        bootstrap_nonce=NONCE,
        derivation_key=DERIVATION_KEY,
        now_fn=lambda: NOW,
    )
    recover_session_capability(
        db, attempt.id, NONCE, derivation_key=DERIVATION_KEY, now_fn=lambda: NOW
    )

    assert DERIVATION_KEY not in str(attempt.active_session_id_hash)
    for event in db.events:
        assert DERIVATION_KEY not in str(event.event_metadata)
        assert NONCE not in str(event.event_metadata)


def test_the_derivation_secret_is_loaded_only_from_its_own_variable():
    """The key must not come from the invitation, database, or Agent Service."""

    from app.core.config import (
        SESSION_CAPABILITY_DERIVATION_SECRET_ENV,
        load_session_capability_derivation_secret,
    )

    assert SESSION_CAPABILITY_DERIVATION_SECRET_ENV == "SESSION_CAPABILITY_DERIVATION_SECRET"

    # A deployment that sets every other secret but not this one gets no key.
    assert (
        load_session_capability_derivation_secret(
            {
                "AGENT_SERVICE_SHARED_SECRET": "s" * 48,
                "DATABASE_URL": "postgresql+psycopg://user:pass@host/db",
                "INITIAL_HR_MANAGEMENT_PASSWORD": "p" * 48,
            }
        )
        is None
    )
    loaded = load_session_capability_derivation_secret(
        {SESSION_CAPABILITY_DERIVATION_SECRET_ENV: DERIVATION_KEY}
    )
    assert loaded is not None
    assert loaded.get_secret_value() == DERIVATION_KEY


def test_a_short_derivation_secret_is_rejected_rather_than_stretched():
    from app.core.config import (
        SESSION_CAPABILITY_DERIVATION_SECRET_ENV,
        load_session_capability_derivation_secret,
    )

    with pytest.raises(ValueError):
        load_session_capability_derivation_secret(
            {SESSION_CAPABILITY_DERIVATION_SECRET_ENV: "too-short"}
        )


def test_the_derivation_secret_is_not_rendered_by_the_loader():
    """``SecretStr`` keeps the key out of a repr or a log of the settings object."""

    from app.core.config import (
        SESSION_CAPABILITY_DERIVATION_SECRET_ENV,
        load_session_capability_derivation_secret,
    )

    loaded = load_session_capability_derivation_secret(
        {SESSION_CAPABILITY_DERIVATION_SECRET_ENV: DERIVATION_KEY}
    )

    assert DERIVATION_KEY not in repr(loaded)
    assert DERIVATION_KEY not in str(loaded)
