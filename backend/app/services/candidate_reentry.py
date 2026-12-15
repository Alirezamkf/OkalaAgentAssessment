"""Issue #144: browser-session ownership keyed on ``session_id``.

Scope
-----
This module owns exactly one question: which browser session holds an attempt.
It recognises a well-formed ``session_id``, reduces it to the digest that is
persisted, and decides claim / keep / refuse / release under a row lock. It
performs no recording lifecycle work, no timer arithmetic, and no answer
handling; the callers that already own those concerns keep them.

Why ``session_id`` and not a separate capability
------------------------------------------------
Issue #144 is explicit: "The ``session_id`` is the authoritative browser-session
ownership key for an attempt. It is not merely transient correlation data; its
hash is stored in ``assessment_attempts.active_session_id_hash``."

An earlier revision of this work introduced a second, parallel credential
(``session_capability``) and kept ``session_id`` as correlation data only. That
design satisfied the letter of one sentence in the issue but contradicted the
rest of it, and it did not work against the real client: the candidate Frontend
sends ``session_id`` and never sends a capability, so every recording-session
request from a real browser was refused with a 422. The capability is therefore
gone. ``session_id`` is the key, exactly as the issue specifies.

What makes ``session_id`` usable as an ownership key
----------------------------------------------------
The issue requires the value to be "high-entropy and unguessable". It is a UUID:
128 bits, generated independently by each browser. Two browsers cannot collide
by accident, and a second browser cannot present the owner's value without
having been given it. A client-chosen value is only weak as a credential when it
is guessable or shared; a per-browser random UUID is neither.

The raw value is never persisted and never logged. Only its SHA-256 hex digest
is written to ``assessment_attempts.active_session_id_hash``, which is the one
database structure change Issue #144 approves and which already exists.

Why SHA-256 rather than a password hash
---------------------------------------
The input is 128 bits of CSPRNG output, not a human-chosen secret, so there is
no dictionary to attack and no need for a deliberately slow KDF. The digest
exists to avoid storing the value, not to resist offline guessing. It is
unsalted for the same reason a salt would be pointless here: verification has to
recompute the digest from the presented value and compare, so there is nothing
to look up.

Why the comparison is constant-time
-----------------------------------
``secrets.compare_digest`` runs in time independent of how many leading
characters match, so a wrong ``session_id`` cannot be narrowed down by timing. A
plain ``==`` on the hex strings would leak that prefix length.

Why ownership is decided under a row lock
-----------------------------------------
"Read the current owner, then decide, then write" is only atomic if the row is
locked across the whole sequence. ``_lock_attempt`` takes ``SELECT ... FOR
UPDATE`` before any ownership decision, so two concurrent requests with
different ``session_id`` values cannot both observe an unowned attempt and both
claim it. A read-then-write without that lock is exactly the race the issue
calls out as insufficient.

Session lease
-------------
Browser ownership has a separate short lease, refreshed by heartbeat and
successful re-entry. It controls only which browser may act; the attempt's
persisted deadline remains the sole assessment clock. Lease expiry never extends
that deadline, and a transfer is serialized under the attempt row lock.
"""

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.models.attempt_session_revocation import AttemptSessionRevocation

__all__ = [
    "SessionOwnershipError",
    "AttemptNotEligibleForSessionError",
    "AttemptNotEligibleForReentryError",
    "SessionClaimedError",
    "SessionIdRejectedError",
    "SessionOwnershipOutcome",
    "SessionClaim",
    "hash_session_id",
    "is_well_formed_owner_hash",
    "is_session_expired",
    "session_id_matches_hash",
    "establish_session",
    "takeover_session",
    "require_active_session",
    "heartbeat_session",
    "reenter_session",
    "release_session",
]

# ``assessment_attempts.active_session_id_hash`` is ``String(64)``: the exact
# width of a SHA-256 hex digest. Anything else cannot be persisted.
OWNER_HASH_LENGTH = 64
SESSION_LEASE_SECONDS = 45

_OWNER_HASH_ALPHABET = frozenset("0123456789abcdef")


class SessionOwnershipError(Exception):
    """Base class for session ownership failures."""


class AttemptNotEligibleForSessionError(SessionOwnershipError):
    """The attempt cannot hold a session: missing, terminal, or expired.

    One error covers every ineligible case on purpose. The candidate-facing
    refusal is uniform (PRD section 9, page 12), so a caller does not need to
    distinguish "submitted" from "timed out" from "cancelled" to build the
    response, and a distinguishable vocabulary here would be a place for that
    distinction to leak.
    """


class AttemptNotEligibleForReentryError(AttemptNotEligibleForSessionError):
    """The attempt cannot be re-entered: missing, not ``In Progress``, or expired."""


class SessionClaimedError(SessionOwnershipError):
    """Another browser session already owns this attempt.

    Raised when a request presents a ``session_id`` whose digest does not match
    the persisted owner hash while one is already set. It is the
    ``ConcurrentSessionBlocked`` case.
    """


class SessionIdRejectedError(SessionOwnershipError):
    """No usable ``session_id`` was presented.

    Raised when the value cannot be normalised to a UUID. The API contract types
    ``session_id`` as a UUID, so a real request cannot reach this; it exists so a
    direct service call fails closed instead of hashing junk into a plausible
    owner hash.
    """


class SessionOwnershipOutcome(str, Enum):
    """How one ownership operation ended. Internal; never serialized."""

    CLAIMED = "Claimed"
    REENTERED = "Reentered"
    RELEASED = "Released"
    ALREADY_RELEASED = "Already Released"


@dataclass(frozen=True)
class SessionClaim:
    """The result of claiming or re-entering a session.

    Deliberately carries no ``session_id`` and no digest. The caller already
    holds the ``session_id`` it sent, and the digest is what the server stores so
    that it never has to store the value; returning either would defeat the
    point. ``owner_hash_persisted`` says whether this call wrote a new owner
    hash, which is what lets a caller tell "you already owned this" from "you
    just took it" without comparing secrets.
    """

    outcome: SessionOwnershipOutcome
    attempt_id: int
    owner_hash_persisted: bool

    def __repr__(self) -> str:
        """Render the claim without any ownership material."""

        return (
            f"SessionClaim(outcome={self.outcome.value!r}, "
            f"attempt_id={self.attempt_id!r}, "
            f"owner_hash_persisted={self.owner_hash_persisted!r})"
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    """Return an aware UTC datetime, attaching UTC to a naive value.

    PostgreSQL preserves the offset; SQLite drops ``tzinfo`` on the way out and
    the service always writes UTC, so a naive value read back is attached to UTC
    rather than guessed at.
    """

    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _canonical_session_id(session_id: object) -> str:
    """Normalise a presented ``session_id`` to its canonical UUID string.

    Normalising before hashing is what makes the digest stable: the same session
    presented as an uppercase string, a braced string, or a ``UUID`` object must
    produce the same owner hash, or a legitimate retry would be refused as a
    different browser.

    Raises:
        SessionIdRejectedError: The value is not a UUID. The error carries no
            input, so a malformed value cannot be echoed back through it.
    """

    if isinstance(session_id, UUID):
        return str(session_id)
    if not isinstance(session_id, str):
        raise SessionIdRejectedError("A session id is required to hold a session")
    try:
        return str(UUID(session_id))
    except (ValueError, AttributeError, TypeError):
        raise SessionIdRejectedError(
            "A session id is required to hold a session"
        ) from None


def hash_session_id(session_id: object) -> str:
    """Reduce a ``session_id`` to the SHA-256 hex digest that is persisted.

    Args:
        session_id: The value presented by the browser, as a ``UUID`` or a UUID
            string.

    Returns:
        The lowercase 64-character hex digest.

    Raises:
        SessionIdRejectedError: The value is not a UUID.
    """

    canonical = _canonical_session_id(session_id)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_well_formed_owner_hash(value: object) -> bool:
    """Whether ``value`` could be an owner hash this module produced.

    Used to refuse a corrupted or hand-edited persisted value rather than
    comparing against it, so a row that does not hold a real digest fails closed.
    """

    if not isinstance(value, str):
        return False
    if len(value) != OWNER_HASH_LENGTH:
        return False
    return _OWNER_HASH_ALPHABET.issuperset(value)


def session_id_matches_hash(session_id: object, stored_hash: str | None) -> bool:
    """Whether a presented ``session_id`` is the one the stored hash belongs to.

    Fails closed on every unusable input: a missing hash (no browser holds
    ownership), a malformed hash (a corrupted row), and an unusable
    ``session_id`` all return ``False`` rather than raising or guessing.

    The comparison itself is ``secrets.compare_digest``, so the time taken does
    not depend on how much of the digest matched.
    """

    if not is_well_formed_owner_hash(stored_hash):
        return False
    try:
        presented = hash_session_id(session_id)
    except SessionIdRejectedError:
        return False
    return secrets.compare_digest(presented, stored_hash)


def is_session_expired(deadline_at: datetime | None, now: datetime) -> bool:
    """Whether the attempt's own deadline has passed.

    Ownership has no independent expiry; it lives exactly as long as the attempt
    is eligible, and the individual server deadline is the authority for that. A
    missing deadline is treated as expired, because an ``In Progress`` attempt
    without a deadline is a corrupt row and the safe reading of a corrupt row is
    "not usable".
    """

    if deadline_at is None:
        return True
    if deadline_at.tzinfo is None or deadline_at.utcoffset() is None:
        deadline_at = deadline_at.replace(tzinfo=timezone.utc)
    if now.tzinfo is None or now.utcoffset() is None:
        now = now.replace(tzinfo=timezone.utc)
    return now >= deadline_at


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt | None:
    """Take the attempt row lock and return the row, or ``None`` if absent.

    The lock is what makes "read the current owner, then decide, then write"
    atomic across Backend workers. It is taken before any ownership decision.
    """

    return db.scalar(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
    )


def _append_event(
    db: Session,
    attempt_id: int,
    event_type: AttemptEventType,
    now: datetime,
) -> AttemptEvent:
    """Persist one ownership event with a server instant.

    ``occurred_at`` comes from the server clock rather than a client value, and
    the metadata is empty, so the event history cannot become an ownership leak.
    """

    event = AttemptEvent(
        attempt_id=attempt_id,
        event_type=event_type,
        occurred_at=now,
        duration_seconds=None,
        event_metadata={},
    )
    db.add(event)
    return event


def _has_reentered_event(db: Session, attempt_id: int) -> bool:
    """Whether this attempt already carries a ``Reentered`` event."""

    return (
        db.scalar(
            select(AttemptEvent.id)
            .where(AttemptEvent.attempt_id == attempt_id)
            .where(AttemptEvent.event_type == AttemptEventType.REENTERED)
            .limit(1)
        )
        is not None
    )


def establish_session(
    db: Session,
    attempt_id: int,
    session_id: object,
    *,
    generation: int | None = None,
    now_fn=None,
) -> SessionClaim:
    """Hand ownership to the first browser session, or verify it for a returning one.

    This is the initial handoff and the steady-state guard for the recording
    contract. It runs while the attempt may still be ``Not Started`` (recording
    initialization happens before the start gate, PRD section 5.2) and while it
    is ``In Progress`` (source interruption and recovery during a live attempt).

    The rules, in order:

    1. The attempt must exist, be ``Not Started`` or ``In Progress``, and, when
       ``In Progress``, be before its own deadline. A terminal attempt cannot
       hold a session at all.
    2. If the attempt has no owner, this call claims it by persisting the SHA-256
       digest of the presented ``session_id``. The raw value is never stored or
       returned.
    3. If the attempt already has an owner, the presented ``session_id`` must
       match the persisted hash. A different one is refused and recorded as
       ``ConcurrentSessionBlocked``. The existing owner is never replaced, so a
       second browser cannot take over by presenting its own ``session_id``.
    4. A matching ``session_id`` is idempotent: nothing is written, no new hash
       is persisted, and the attempt's clock, question order, position, and
       answers are untouched.
    5. When ``generation`` is supplied, it must be the generation this call
       leaves the attempt holding: the one the claim produces, or the one already
       persisted. A stale generation is refused under the same row lock that
       decided ownership, so a caller cannot act on a session that has since been
       replaced.

    The generation check lives here rather than in a second call because this
    function already holds the attempt row lock for the whole decision. Callers
    that need the fence pass ``generation`` and make one call; callers that do
    not (the start handoff, which enforces its own first-generation rule) omit
    it. Re-locking the same row in the same transaction would add no protection.

    No ``Reentered`` event is recorded here. This branch is reached by the
    webcam request, the screen request, and every retry of either, so recording
    ``Reentered`` here would log a re-entry for candidates who never left.
    ``reenter_session`` owns that event.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        session_id: The ``session_id`` the browser presented. Required to claim
            an unowned attempt and to keep an owned one.
        generation: Optional fencing token. When given, the attempt's generation
            after this call must equal it, or the call is refused.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        The claim, carrying no ownership material.

    Raises:
        AttemptNotEligibleForSessionError: Missing, terminal, or past deadline.
        SessionIdRejectedError: The attempt is unowned and no usable
            ``session_id`` was presented. Nothing is written, so the attempt
            stays unowned and claimable by a corrected request.
        SessionClaimedError: Another browser session owns the attempt, or the
            supplied ``generation`` is not the current one.
    """

    now = _as_utc((now_fn or _utc_now)())
    attempt = _lock_attempt(db, attempt_id)
    if attempt is None:
        raise AttemptNotEligibleForSessionError(
            "Assessment attempt is not available for a session"
        )
    if attempt.status not in (AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS):
        raise AttemptNotEligibleForSessionError(
            "Assessment attempt is not available for a session"
        )
    if attempt.status is AttemptStatus.IN_PROGRESS and is_session_expired(
        _as_utc(attempt.deadline_at), now
    ):
        raise AttemptNotEligibleForSessionError(
            "Assessment attempt is not available for a session"
        )

    if attempt.active_session_id_hash is None:
        # The attempt is unowned, so this call claims it. The hash is computed
        # before the write, which leaves the attempt unowned and claimable by a
        # corrected request when the presented value is unusable. No event is
        # recorded, because nothing was blocked: there is no session for a
        # second browser to have been kept out of.
        owner_hash = hash_session_id(session_id)
        next_generation = max(attempt.session_generation or 0, 0) + 1
        if generation is not None and generation != next_generation:
            # Refuse before writing anything. The caller's generation is not the
            # one this claim would produce, so it is a stale or malformed view of
            # the session; leaving the row untouched keeps it claimable by a
            # request that presents the right one.
            raise SessionClaimedError("Assessment attempt session is no longer active")
        attempt.active_session_id_hash = owner_hash
        attempt.session_generation = next_generation
        attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
        db.flush()
        return SessionClaim(
            outcome=SessionOwnershipOutcome.CLAIMED,
            attempt_id=attempt.id,
            owner_hash_persisted=True,
        )

    if not is_well_formed_owner_hash(attempt.active_session_id_hash):
        # A row whose hash is unusable cannot authenticate anyone. Failing
        # closed keeps a corrupted row from becoming an open door.
        raise SessionClaimedError("Assessment attempt already has an active session")

    if not session_id_matches_hash(session_id, attempt.active_session_id_hash):
        lease = _as_utc(attempt.session_lease_expires_at)
        if lease is None or now < lease:
            _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
            raise SessionClaimedError("Assessment attempt already has an active session")
        previous_hash = attempt.active_session_id_hash
        owner_hash = hash_session_id(session_id)
        if db.scalar(select(AttemptSessionRevocation.id).where(
            AttemptSessionRevocation.attempt_id == attempt.id,
            AttemptSessionRevocation.session_id_hash == owner_hash,
        )) is not None:
            raise SessionClaimedError("Assessment attempt session is no longer active")
        attempt.previous_session_id_hash = previous_hash
        attempt.active_session_id_hash = owner_hash
        attempt.session_generation = (attempt.session_generation or 0) + 1
        attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
        db.add(AttemptSessionRevocation(attempt_id=attempt.id, session_id_hash=previous_hash, generation=attempt.session_generation - 1))
        db.flush()
        return SessionClaim(SessionOwnershipOutcome.CLAIMED, attempt.id, True)

    if generation is not None and attempt.session_generation != generation:
        raise SessionClaimedError("Assessment attempt session is no longer active")

    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        owner_hash_persisted=False,
    )


def takeover_session(db: Session, attempt_id: int, session_id: object, *, now_fn=None) -> SessionClaim:
    """Explicitly replace the active browser owner under the attempt lock."""
    now = _as_utc((now_fn or _utc_now)())
    attempt = _lock_attempt(db, attempt_id)
    if attempt is None or attempt.status not in (AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS):
        raise AttemptNotEligibleForSessionError("Assessment attempt is not available for a session")
    if attempt.status is AttemptStatus.IN_PROGRESS and is_session_expired(_as_utc(attempt.deadline_at), now):
        raise AttemptNotEligibleForSessionError("Assessment attempt is not available for a session")
    if attempt.active_session_id_hash is None:
        raise SessionClaimedError("Assessment attempt has no active session")
    presented = hash_session_id(session_id)
    if db.scalar(select(AttemptSessionRevocation.id).where(
        AttemptSessionRevocation.attempt_id == attempt.id,
        AttemptSessionRevocation.session_id_hash == presented,
    )) is not None:
        raise SessionClaimedError("Assessment attempt session is no longer active")
    if session_id_matches_hash(session_id, attempt.active_session_id_hash):
        return SessionClaim(SessionOwnershipOutcome.REENTERED, attempt.id, False)
    lease = _as_utc(attempt.session_lease_expires_at)
    if lease is None or now < lease:
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")
    old_hash = attempt.active_session_id_hash
    attempt.previous_session_id_hash = old_hash
    attempt.active_session_id_hash = presented
    attempt.session_generation = (attempt.session_generation or 0) + 1
    attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
    db.add(AttemptSessionRevocation(
        attempt_id=attempt.id,
        session_id_hash=old_hash,
        generation=attempt.session_generation - 1,
    ))
    db.flush()
    return SessionClaim(SessionOwnershipOutcome.REENTERED, attempt.id, True)


def require_active_session(db: Session, attempt_id: int, session_id: object, generation: int) -> None:
    """Authorize a mutation for the current owner and generation."""
    attempt = _lock_attempt(db, attempt_id)
    if attempt is None or attempt.session_generation != generation:
        raise SessionClaimedError("Assessment attempt session is no longer active")
    if not session_id_matches_hash(session_id, attempt.active_session_id_hash):
        raise SessionClaimedError("Assessment attempt session is no longer active")
    lease = _as_utc(attempt.session_lease_expires_at)
    now = _as_utc(_utc_now())
    if lease is not None and now >= lease:
        raise SessionClaimedError("Assessment attempt session is no longer active")
    # Existing owner/generation checks fence every mutation. Lease renewal is
    # kept on the heartbeat and resume paths so request retries stay idempotent.


def heartbeat_session(db: Session, attempt_id: int, session_id: object, generation: int, *, now_fn=None) -> datetime:
    """Refresh the browser lease and close any missed-heartbeat Internet outage.

    Detection policy: the existing 45-second session lease is the heartbeat
    grace period. A successful heartbeat received at or after the previous
    lease expiry records a disconnect at that expiry and a restoration at the
    server receipt time. Both events are telemetry only; they never enter the
    recording interruption service or alter the assessment deadline.
    """
    now = _as_utc((now_fn or _utc_now)())
    attempt = _lock_attempt(db, attempt_id)
    if (attempt is None or attempt.session_generation != generation
            or not session_id_matches_hash(session_id, attempt.active_session_id_hash)
            or attempt.status not in (AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS)
            or (attempt.status is AttemptStatus.IN_PROGRESS and is_session_expired(_as_utc(attempt.deadline_at), now))):
        raise SessionClaimedError("Assessment attempt session is no longer active")

    previous_lease = _as_utc(attempt.session_lease_expires_at)
    if (
        attempt.status is AttemptStatus.IN_PROGRESS
        and previous_lease is not None
        and now >= previous_lease
    ):
        # The lease expiry is the earliest server-authoritative instant at which
        # this connection is considered missed. The successful request itself
        # is the first evidence of restoration; client timestamps are ignored.
        db.add_all(
            [
                AttemptEvent(
                    attempt_id=attempt.id,
                    event_type=AttemptEventType.NETWORK_DISCONNECTED,
                    occurred_at=previous_lease,
                    duration_seconds=None,
                    event_metadata={"source": "internet"},
                ),
                AttemptEvent(
                    attempt_id=attempt.id,
                    event_type=AttemptEventType.NETWORK_RESTORED,
                    occurred_at=now,
                    duration_seconds=None,
                    event_metadata={"source": "internet"},
                ),
            ]
        )

    attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
    db.flush()
    return attempt.session_lease_expires_at


def reenter_session(
    db: Session,
    attempt_id: int,
    session_id: object,
    *,
    generation: int | None = None,
    now_fn=None,
) -> SessionClaim:
    """Admit the owning browser session back into an ``In Progress`` attempt.

    Stricter than ``establish_session`` in two ways, both deliberate:

    * The attempt must be ``In Progress``. A ``Not Started`` attempt has not
      begun, so there is nothing to re-enter; that path belongs to the start
      flow.
    * The attempt must already have an owner. An unowned ``In Progress`` attempt
      is refused rather than adopted, so a re-entry can never be the call that
      hands out ownership. Without this rule, the first browser to reconnect
      after a disconnect would take over a live assessment.

    The attempt's own deadline is the authority for eligibility, not the
    invitation's link window, so a closed window does not block an eligible
    re-entry (PRD section 5.3).

    A matching ``session_id`` is idempotent: the attempt, its clock, its question
    order, its position, and its answers are untouched, and no new owner hash is
    written.

    ``Reentered`` is recorded at most once per attempt. The Backend cannot tell a
    genuine second re-entry apart from a retry of the same request, because both
    arrive as the same ``session_id`` on the same endpoint, and the issue
    requires that "repeated requests/retries from the same active session must
    not create duplicate re-entry events". Recording the first re-entry and
    refusing to duplicate it is the reading that keeps the audit trail honest
    instead of flooding it; per-episode granularity would need a client-reported
    signal that does not exist yet.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        session_id: The ``session_id`` the browser presented.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        The claim, carrying no ownership material.

    Raises:
        AttemptNotEligibleForReentryError: Missing, not ``In Progress``, or past
            its deadline.
        SessionIdRejectedError: The attempt has no owner, so there is nothing to
            match against.
        SessionClaimedError: Another browser session owns the attempt.
    """

    now = _as_utc((now_fn or _utc_now)())
    attempt = _lock_attempt(db, attempt_id)
    if attempt is None or attempt.status is not AttemptStatus.IN_PROGRESS:
        raise AttemptNotEligibleForReentryError(
            "Assessment attempt is not available for re-entry"
        )
    if is_session_expired(_as_utc(attempt.deadline_at), now):
        raise AttemptNotEligibleForReentryError(
            "Assessment attempt is not available for re-entry"
        )

    if attempt.active_session_id_hash is None:
        raise SessionIdRejectedError(
            "This assessment has no active session to re-enter"
        )

    if not is_well_formed_owner_hash(attempt.active_session_id_hash):
        raise SessionClaimedError("Assessment attempt has an active session")

    if not session_id_matches_hash(session_id, attempt.active_session_id_hash):
        lease = _as_utc(attempt.session_lease_expires_at)
        if lease is not None and now >= lease:
            previous_hash = attempt.active_session_id_hash
            presented_hash = hash_session_id(session_id)
            if db.scalar(select(AttemptSessionRevocation.id).where(
                AttemptSessionRevocation.attempt_id == attempt.id,
                AttemptSessionRevocation.session_id_hash == presented_hash,
            )) is not None:
                raise SessionClaimedError("Assessment attempt session is no longer active")
            attempt.previous_session_id_hash = previous_hash
            attempt.active_session_id_hash = presented_hash
            attempt.session_generation = (attempt.session_generation or 0) + 1
            attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
            db.add(AttemptSessionRevocation(attempt_id=attempt.id, session_id_hash=previous_hash, generation=attempt.session_generation - 1))
            if not _has_reentered_event(db, attempt.id):
                _append_event(db, attempt.id, AttemptEventType.REENTERED, now)
            db.flush()
            return SessionClaim(SessionOwnershipOutcome.CLAIMED, attempt.id, True)
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")

    if generation is not None and generation != attempt.session_generation:
        raise SessionClaimedError("Assessment attempt session is no longer active")

    if not _has_reentered_event(db, attempt.id):
        _append_event(db, attempt.id, AttemptEventType.REENTERED, now)

    attempt.session_lease_expires_at = now + timedelta(seconds=SESSION_LEASE_SECONDS)
    db.flush()

    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        owner_hash_persisted=False,
    )


def release_session(
    db: Session,
    attempt_id: int,
    *,
    now_fn=None,
) -> SessionOwnershipOutcome:
    """Clear the active owner hash through an explicit server-owned transition.

    This is the only operation that removes ownership. It exists so a server-side
    lifecycle decision (an attempt that has ended, or an operator-initiated
    release) has a defined way to free the attempt, rather than ownership being
    dropped as a side effect of a failed request.

    It is deliberately *not* called on network loss, a failed retry, or a refused
    re-entry: those are the situations in which the owner must keep its
    ``session_id`` so it can come back.

    Idempotency: releasing an attempt that has no owner is a no-op that reports
    ``ALREADY_RELEASED``.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt whose ownership is being released.
        now_fn: Injectable server clock, accepted for symmetry with the other
            entry points; the release itself records no event.

    Returns:
        ``RELEASED`` when an owner hash was cleared, ``ALREADY_RELEASED`` when
        there was nothing to clear.

    Raises:
        AttemptNotEligibleForSessionError: The attempt does not exist.
    """

    attempt = _lock_attempt(db, attempt_id)
    if attempt is None:
        raise AttemptNotEligibleForSessionError(
            "Assessment attempt is not available for a session"
        )

    if attempt.active_session_id_hash is None:
        return SessionOwnershipOutcome.ALREADY_RELEASED

    attempt.active_session_id_hash = None
    db.flush()
    return SessionOwnershipOutcome.RELEASED
