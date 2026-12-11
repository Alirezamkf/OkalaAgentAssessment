"""Issue #144: candidate assessment re-entry and single-browser session ownership.

Scope
-----
This service decides who owns a live assessment attempt, and lets the owning
browser back in. It does not start an attempt (Issue #120 owns activation), does
not create a second attempt, does not touch the recording interruption
calculations (Issue #140 owns those), and exposes no endpoint.

Authority
---------
The approved PRD governs this service:

* Section 5.2 (page 4): identity (step 3), consent (step 4), camera and screen
  checks (step 5), and only then the start (step 6). Recording initialization
  therefore happens while the attempt is still ``Not Started``.
* Section 5.3 (page 5): closing the browser or losing connectivity allows
  re-entry with the same link while the attempt is ``In Progress`` and before
  the deadline, and the remaining time is not reset. A closed link window does
  not end an attempt that already started.
* Section 6.2 (page 5): ``In Progress`` means the attempt has started and the
  deadline has not expired. Every other state is terminal or not yet started.
* Section 9 (page 12): a concurrent second session is not allowed.
* Section 8 (page 11): the approved event types include ``Reentered`` and
  ``ConcurrentSessionBlocked``. Both already exist in
  ``app.models.attempt_event.AttemptEventType``; this service introduces no new
  event type. This service records ``ConcurrentSessionBlocked`` only. It does
  not record ``Reentered``: that event is client-reported, and no client event
  ingestion path exists yet (deferred to a separate issue).
* FR-23 (page 8) and DD-09 (page 16): a recording stop longer than 120 seconds
  marks the attempt ``Interrupted``. That decision belongs to the interruption
  service and is not re-derived here.

Two entry points, deliberately different
----------------------------------------
``establish_session`` is the **initial handoff** and the steady-state guard. It
runs on the recording-session contract, which is the earliest existing
candidate-facing exchange that is authenticated by the invitation token and runs
before either recording source reaches ``Recording``. The browser arrives already
holding a capability it generated itself; an unowned attempt is claimed by
persisting the digest of that capability, and an owned attempt must present the
matching one.

``reenter_session`` is the **re-entry** path. It requires the attempt to already
have an owner and refuses an unowned one. That asymmetry is the whole point of
Issue #144: if re-entry could claim an unowned attempt, the first browser to ask
after a disconnect would take over a live assessment, which is exactly the
takeover requirement 6 forbids. An ``In Progress`` attempt with no owner is
therefore refused rather than adopted. That fails closed and can lock out a
legacy attempt created before this feature, which is the correct trade: the
alternative is an open door onto a running exam.

Why the browser generates the capability
----------------------------------------
The capability is 32 bytes of the browser's own CSPRNG, encoded as 43 URL-safe
Base64 characters. The Backend never generates, derives, recovers, or returns it;
it only checks the shape, hashes the value with SHA-256, and stores that digest.

This replaced an earlier design in which the server derived the capability from a
client-supplied bootstrap nonce plus a Backend-only key, so a lost response could
be re-issued. That design was unsound: the nonce was not a secret, so a second
browser that learned or guessed it could recompute the owner's capability and
take over the attempt. Client generation removes the problem at the root, because
there is nothing for the server to reproduce and no derivation key to protect.

Retry safety comes from the browser, not the server. The browser persists its
capability before its first request and resends the same value on every retry. If
the first transaction committed, the digest matches and the retry is idempotent;
if it did not commit, the attempt is still unowned and the retry claims it. The
only unrecoverable case is the browser losing its own storage, which is a
candidate-facing problem the Frontend contract documents rather than a server
recovery path.

Why ownership lives on the attempt row
--------------------------------------
``assessment_attempts`` is already the single durable owner of one candidate's
participation in one exam. Adding a second table for sessions would introduce a
second lifecycle that could disagree with the attempt's own status and deadline.
The capability digest is therefore one nullable column on that row, and the
attempt's status and deadline remain the only authority for whether the session
is still live.

Concurrency
-----------
Checking ownership and taking it must be one atomic step, or two browsers can
both observe "no owner" and both claim the attempt. Every mutating entry point
takes ``SELECT ... FOR UPDATE`` on the attempt row first, following the lock
order Issue #112 establishes (exam -> invitation -> attempt). This service takes
only the attempt lock, which is the last step of that order, so it cannot
deadlock against a caller already holding the earlier locks.

``FOR UPDATE`` is a no-op on SQLite, so only a real PostgreSQL server proves the
serialization; the database-free tests prove the decision logic and the
idempotency rules.

Transaction ownership
---------------------
The caller owns the transaction. This service flushes but never commits and
never rolls back, matching Issue #110, #116, and #120. A caller rollback leaves
the attempt exactly as it was, including its capability.

Why the capability is not cleared on network loss
-------------------------------------------------
Requirement 8 of Issue #144 forbids invalidating the capability on ordinary
network loss or a failed retry, and it is right to: a dropped connection is the
normal case this whole feature exists for. The capability is therefore cleared
only by an explicit server-owned lifecycle transition (``release_session``),
never by a read, a refusal, or a retry.

Why a lost initial response is recoverable
------------------------------------------
The handoff is not atomic across the network. The digest can be persisted and the
response still lost to a dropped connection, a proxy timeout, or a closed tab.
Because the browser generated the capability and persisted it before sending the
first request, it still holds the value after a lost response and simply resends
it. The server needs no recovery path at all: a retry whose digest matches is
idempotent, and a retry against a still-unowned attempt claims it normally.

The one case that cannot be recovered server-side is the browser losing its own
storage (a cleared session store, a different browser, a private window). There
is no way for the server to re-issue a value it never knew, and inventing one
would be the takeover this feature forbids. That case is documented in the
Frontend integration contract as a candidate-facing dead end rather than papered
over with a server-side recovery mechanism.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_event import AttemptEvent, AttemptEventType
from app.services.session_capability import (
    capability_matches_digest,
    digest_session_capability,
    is_capability_expired,
    is_well_formed_capability,
    is_well_formed_digest,
)

__all__ = [
    "SessionOwnershipError",
    "AttemptNotEligibleForSessionError",
    "AttemptNotEligibleForReentryError",
    "SessionClaimedError",
    "SessionCapabilityRejectedError",
    "SessionOwnershipOutcome",
    "SessionClaim",
    "establish_session",
    "reenter_session",
    "release_session",
]


class SessionOwnershipError(Exception):
    """Base class for session ownership failures."""


class AttemptNotEligibleForSessionError(SessionOwnershipError):
    """The attempt cannot hold a session: missing, terminal, or expired.

    One error covers every ineligible case on purpose. The candidate-facing
    refusal is uniform (section 9, page 12), so a caller does not need to
    distinguish "submitted" from "timed out" from "cancelled" to build the
    response, and a distinguishable vocabulary here would be a place for that
    distinction to leak.
    """


class AttemptNotEligibleForReentryError(AttemptNotEligibleForSessionError):
    """The attempt cannot be re-entered: missing, not ``In Progress``, or expired."""


class SessionClaimedError(SessionOwnershipError):
    """Another browser already owns this attempt's active session.

    Raised when a request presents no capability, a malformed one, or a
    capability that does not match the persisted digest while one is already
    set. It is the ``ConcurrentSessionBlocked`` case.
    """


class SessionCapabilityRejectedError(SessionOwnershipError):
    """A capability was required and none usable was presented.

    Raised by ``reenter_session`` for an unowned attempt, so a re-entry can never
    silently adopt a session nobody handed out.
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

    ``capability`` is always ``None``. The browser generates the capability and
    the Backend never produces, derives, recovers, or returns it, so there is no
    raw value for this object to carry. The field is retained so callers and tests
    can assert that nothing is ever handed back. The dataclass overrides
    ``__repr__`` so an accidental log of this object cannot leak anything.

    ``digest_persisted`` says whether this call wrote a new digest, which is what
    lets a caller tell "you already owned this" from "you just took it" without
    comparing capabilities.
    """

    outcome: SessionOwnershipOutcome
    attempt_id: int
    capability: str | None
    digest_persisted: bool

    def __repr__(self) -> str:
        """Render the claim without the capability."""

        return (
            f"SessionClaim(outcome={self.outcome.value!r}, "
            f"attempt_id={self.attempt_id!r}, "
            f"capability=<redacted>, "
            f"digest_persisted={self.digest_persisted!r})"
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
    the metadata carries no capability, digest, or token, so the event history
    cannot become a credential leak.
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


def establish_session(
    db: Session,
    attempt_id: int,
    presented_capability: str | None,
    *,
    now_fn=None,
) -> SessionClaim:
    """Hand ownership to the first browser, or verify it for a returning one.

    This is the initial handoff and the steady-state guard for the recording
    contract. It runs while the attempt may still be ``Not Started`` (recording
    initialization happens before the start gate, section 5.2) and while it is
    ``In Progress`` (source interruption and recovery during a live attempt).

    The rules, in order:

    1. The attempt must exist, be ``Not Started`` or ``In Progress``, and, when
       ``In Progress``, be before its own deadline. A terminal attempt cannot
       hold a session at all.
    2. If the attempt has no owner, this call claims it by persisting the SHA-256
       digest of the capability the browser presented. The raw value is never
       stored, generated, or returned: the browser already holds it.
    3. If the attempt already has an owner, the presented capability must match
       the persisted digest. A different, missing, or malformed capability is
       refused and recorded as ``ConcurrentSessionBlocked``. The existing owner is
       never replaced, so a second browser cannot take over by supplying its own
       capability, its own session id, or any other client-chosen value.
    4. A matching capability is idempotent: nothing is written, no new digest is
       persisted, and the attempt's clock, question order, position, and answers
       are untouched.

    There is no nonce and no derivation step. A claim requires only a well-formed
    capability, and it is refused before anything is written when the presented
    value is missing or malformed, so the attempt stays unowned and claimable by a
    corrected request.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        presented_capability: The capability the browser presented. Required to
            claim an unowned attempt and to keep an owned one.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        The claim. ``capability`` is always ``None``: the Backend never hands the
        raw value back.

    Raises:
        AttemptNotEligibleForSessionError: Missing, terminal, or past deadline.
        SessionCapabilityRejectedError: The attempt has no owner and no usable
            capability was presented. Nothing is written, so the attempt stays
            unowned and claimable by a corrected request.
        SessionClaimedError: Another browser owns the attempt.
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
    if attempt.status is AttemptStatus.IN_PROGRESS and is_capability_expired(
        _as_utc(attempt.deadline_at), now
    ):
        raise AttemptNotEligibleForSessionError(
            "Assessment attempt is not available for a session"
        )

    if attempt.active_session_id_hash is None:
        # The browser generated this capability and persisted it before sending
        # the request, so the server only has to record the digest. A missing or
        # malformed value is refused here, before any write, which leaves the
        # attempt unowned and claimable by a corrected request. There is no
        # server-side generation and no derivation key: a value the server
        # invented could never be presented again by the browser, and deriving one
        # from a client-chosen input is exactly the takeover this design removes.
        # No event is recorded, because nothing was blocked: there is no session
        # for a second browser to have been kept out of.
        if not is_well_formed_capability(presented_capability):
            raise SessionCapabilityRejectedError(
                "A session capability is required to establish a session"
            )
        attempt.active_session_id_hash = digest_session_capability(
            presented_capability
        )
        db.flush()
        return SessionClaim(
            outcome=SessionOwnershipOutcome.CLAIMED,
            attempt_id=attempt.id,
            capability=None,
            digest_persisted=True,
        )

    if not is_well_formed_digest(attempt.active_session_id_hash):
        # A row whose digest is unusable cannot authenticate anyone. Failing
        # closed keeps a corrupted row from becoming an open door.
        raise SessionClaimedError("Assessment attempt already has an active session")

    if not capability_matches_digest(
        presented_capability or "", attempt.active_session_id_hash
    ):
        # The persisted digest is the only authority. A second browser's own
        # capability does not match it, and no client-chosen value can be
        # substituted for it, so this is a blocked takeover and is recorded.
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")

    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        capability=None,
        digest_persisted=False,
    )



def reenter_session(
    db: Session,
    attempt_id: int,
    presented_capability: str | None,
    *,
    now_fn=None,
) -> SessionClaim:
    """Admit the owning browser back into an ``In Progress`` attempt.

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
    re-entry (section 5.3).

    A matching capability is idempotent: the attempt, its clock, its question
    order, its position, and its answers are untouched, and no new digest is
    written. No ``Reentered`` event is recorded here: this branch is also reached
    by the second recording source and by a plain retry, so the Backend cannot
    tell a genuine re-entry apart from them. See the note at the return.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        presented_capability: The capability the browser presented, if any.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        The claim. ``capability`` is always ``None`` here: re-entry never mints.

    Raises:
        AttemptNotEligibleForReentryError: Missing, not ``In Progress``, or past
            its deadline.
        SessionCapabilityRejectedError: The attempt has no owner, so there is no
            capability to match.
        SessionClaimedError: Another browser owns the attempt.
    """

    now = _as_utc((now_fn or _utc_now)())
    attempt = _lock_attempt(db, attempt_id)
    if attempt is None or attempt.status is not AttemptStatus.IN_PROGRESS:
        raise AttemptNotEligibleForReentryError(
            "Assessment attempt is not available for re-entry"
        )
    if is_capability_expired(_as_utc(attempt.deadline_at), now):
        raise AttemptNotEligibleForReentryError(
            "Assessment attempt is not available for re-entry"
        )

    if attempt.active_session_id_hash is None:
        raise SessionCapabilityRejectedError(
            "This assessment has no active session to re-enter"
        )

    if not is_well_formed_digest(attempt.active_session_id_hash):
        raise SessionClaimedError("Assessment attempt has an active session")

    if not capability_matches_digest(
        presented_capability or "", attempt.active_session_id_hash
    ):
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")

    # No event is written here. ``Reentered`` is a client-reported event: the
    # browser knows it genuinely re-entered an assessment, and the Backend cannot
    # tell that apart from the second recording source of the same initialization
    # exchange, a plain retry of the first request, or a repeated capability
    # presentation. All of those reach this same successful branch, so inferring
    # ``Reentered`` from reaching it would record the event for candidates who
    # never re-entered. Client event ingestion does not exist yet; it is deferred
    # to a separate issue. ``ConcurrentSessionBlocked`` above is different: a
    # refused takeover is a server-observed fact, so it is recorded here.
    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        capability=None,
        digest_persisted=False,
    )


def release_session(
    db: Session,
    attempt_id: int,
    *,
    now_fn=None,
) -> SessionOwnershipOutcome:
    """Clear the active capability through an explicit server-owned transition.

    This is the only operation that removes ownership. It exists so a server-side
    lifecycle decision (an attempt that has ended, or an operator-initiated
    release) has a defined way to free the attempt, rather than the capability
    being dropped as a side effect of a failed request.

    It is deliberately *not* called on network loss, a failed retry, or a
    refused re-entry: those are the situations in which the owner must keep its
    capability so it can come back.

    Idempotency: releasing an attempt that has no owner is a no-op that reports
    ``ALREADY_RELEASED``.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt whose ownership is being released.
        now_fn: Injectable server clock, accepted for symmetry with the other
            entry points; the release itself records no event.

    Returns:
        ``RELEASED`` when a digest was cleared, ``ALREADY_RELEASED`` when there
        was nothing to clear.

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
