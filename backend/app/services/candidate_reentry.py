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
  event type.
* FR-23 (page 8) and DD-09 (page 16): a recording stop longer than 120 seconds
  marks the attempt ``Interrupted``. That decision belongs to the interruption
  service and is not re-derived here.

Two entry points, deliberately different
----------------------------------------
``establish_session`` is the **initial handoff**. It runs on the recording-session
contract, which is the earliest existing candidate-facing exchange that is
authenticated by the invitation token and runs before either recording source
reaches ``Recording``. An unowned attempt is claimed here and the raw capability
is returned to that browser; an owned attempt must present the matching
capability.

``recover_session_capability`` is the **lost-response retry**. It exists because
the handoff is not atomic across the network: the digest can be persisted and the
response still lost. It re-derives the capability from the browser's bootstrap
nonce and hands the same value back without writing anything. It never claims an
unowned attempt, so it cannot become a takeover path.

``reenter_session`` is the **re-entry** path. It requires the attempt to already
have an owner and refuses an unowned one. That asymmetry is the whole point of
Issue #144: if re-entry could claim an unowned attempt, the first browser to ask
after a disconnect would take over a live assessment, which is exactly the
takeover requirement 6 forbids. An ``In Progress`` attempt with no owner is
therefore refused rather than adopted. That fails closed and can lock out a
legacy attempt created before this feature, which is the correct trade: the
alternative is an open door onto a running exam.

All three refuse an unowned attempt rather than adopting it, so none of them can
be the call that hands out ownership to whoever asks first.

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
response still lost to a dropped connection, a proxy timeout, or a closed tab,
which would leave the attempt owned by a browser that never learned its
capability. Refusing the retry would strand the candidate; letting any retry
claim the attempt would be the takeover this feature forbids. The capability is
therefore derived from a client-generated bootstrap nonce and a Backend-only
derivation key, so the same browser retrying with the same nonce reproduces the
same value and nothing has to be stored to make that possible. The nonce is not a
credential: any browser can choose one, and only the derivation key turns it into
a capability that matches the persisted digest.

Because recoverability is the point, a claim that could not be recovered is not
made at all. There is no minted fallback: a random capability cannot be
reproduced, so persisting one would create exactly the unrecoverable ownership
this design exists to prevent. A claim therefore requires a usable derivation key
and a well-formed nonce, and is refused before any write when either is absent.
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
    derive_session_capability,
    digest_session_capability,
    is_capability_expired,
    is_well_formed_bootstrap_nonce,
    is_well_formed_digest,
)

__all__ = [
    "SessionOwnershipError",
    "AttemptNotEligibleForSessionError",
    "AttemptNotEligibleForReentryError",
    "SessionClaimedError",
    "SessionCapabilityRejectedError",
    "SessionBootstrapNonceError",
    "SessionBootstrapUnavailableError",
    "SessionOwnershipOutcome",
    "SessionClaim",
    "establish_session",
    "recover_session_capability",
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


class SessionBootstrapNonceError(SessionOwnershipError):
    """A claim was attempted without a usable bootstrap nonce.

    This is a *client* error, not a server fault. The browser is required to
    generate a 64-character lowercase hexadecimal nonce and resend it verbatim on
    every retry, so a missing or malformed value means the request itself is
    incomplete or wrong. It is kept distinct from
    ``SessionBootstrapUnavailableError`` so the route can answer 422 and let the
    Frontend fix its request, instead of reporting a 500 that would look like a
    deployment problem and invite a pointless retry loop.

    Nothing is written: the refusal is raised before the digest is persisted, so
    the attempt stays unowned and remains claimable by a corrected request.
    """


class SessionBootstrapUnavailableError(SessionOwnershipError):
    """The retry path cannot run because the server has no derivation key.

    Raised by ``recover_session_capability`` when the deployment has not
    configured a session capability derivation secret. It is a server
    configuration failure, not a candidate error: the refusal is distinguishable
    here so the caller can fail the request as an operational fault instead of
    telling a legitimate browser that its session is gone. Nothing is written and
    the persisted digest is left exactly as it was.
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

    ``capability`` is the raw value and is the only place it exists on the
    server. It is populated when this call produced the capability, either by
    claiming an unowned attempt or by re-deriving it for the browser whose initial
    response was lost. It is ``None`` on an ordinary idempotent re-entry, where
    the caller already holds it. The dataclass overrides ``__repr__`` so an
    accidental log of this object cannot leak it.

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
    bootstrap_nonce: str | None = None,
    derivation_key: str | None = None,
    now_fn=None,
) -> SessionClaim:
    """Hand ownership to the first browser, or verify it for a returning one.

    This is the initial handoff and the steady-state guard for the recording
    contract. It runs while the attempt may still be ``Not Started`` (recording
    initialization happens before the start gate, section 5.2) and while it is
    ``In Progress`` (source interruption and recovery during a live attempt).

    The rules, in order:

    1. The attempt must exist, be ``Not Started`` or ``In Progress``, and — when
       ``In Progress`` — be before its own deadline. A terminal attempt cannot
       hold a session at all.
    2. If the attempt has no owner, this call claims it: a capability is produced,
       only its digest is persisted, and the raw value is returned once. This is
       the only moment the raw capability exists on the server.
    3. If the attempt already has an owner, the presented capability must match
       it. A different, missing, or malformed capability is refused and recorded
       as ``ConcurrentSessionBlocked``. The existing owner is never replaced, so
       a second browser cannot take over by supplying its own session id.
    4. A matching capability is idempotent: nothing is written, no new digest is
       persisted, and the attempt's clock, question order, position, and answers
       are untouched.

    How the capability is produced
    ------------------------------
    The capability is always *derived*: a keyed function of the browser's bootstrap
    nonce and the server's derivation key. There is no random/minted path, and that
    is a deliberate tightening rather than an omission. A minted capability cannot
    be reproduced, so a claim made with one is unrecoverable if its response is
    lost, and an unrecoverable claim is the exact defect this issue removes. A
    claim therefore requires both a well-formed nonce and a usable derivation key,
    and is refused before anything is written when either is missing.

    The nonce is not authority. It is client-chosen, so any second browser can
    choose the same one; what it cannot do is produce the capability, because that
    needs the derivation key. Ownership is still decided solely by the persisted
    digest.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        presented_capability: The capability the browser presented, if any.
        bootstrap_nonce: The browser's stable bootstrap nonce. Required to claim an
            unowned attempt; also the input that lets a lost response be recovered.
        derivation_key: The Backend-only derivation secret. Required to claim.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        The claim. ``capability`` is populated when this call produced it, which is
        the initial claim and the lost-response recovery.

    Raises:
        AttemptNotEligibleForSessionError: Missing, terminal, or past deadline.
        SessionClaimedError: Another browser owns the attempt.
        SessionBootstrapNonceError: A claim was attempted without a well-formed
            bootstrap nonce. This is a client error and the route answers 422.
            Nothing was written, so the attempt is still unowned and still
            claimable by a corrected request.
        SessionBootstrapUnavailableError: A claim was attempted without a usable
            derivation key. This is a server configuration error and the route
            answers 500. Nothing was written, so the attempt is still unowned and
            still claimable once the deployment is configured.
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
        # A claim must be recoverable. The digest can be persisted and the response
        # still lost, and the only way to hand the same capability back is to
        # re-derive it from the browser's nonce and the server's key. So a claim
        # that cannot be derived is not made at all: a minted capability would be
        # unrecoverable, which is exactly the defect this issue exists to remove.
        # The refusal happens here, before the digest is written, so a missing or
        # unusable secret leaves the attempt unowned and claimable rather than
        # owned by a browser that can never prove it.
        #
        # The two refusals are deliberately different types. A missing key is the
        # deployment's fault (500); a missing or malformed nonce is the request's
        # fault (422). The key is checked first so that a deployment which is
        # simply not configured reports that, rather than blaming the browser for
        # a nonce it may well have sent correctly.
        if not derivation_key:
            raise SessionBootstrapUnavailableError(
                "Session capability derivation is not configured"
            )
        if not is_well_formed_bootstrap_nonce(bootstrap_nonce):
            raise SessionBootstrapNonceError(
                "A bootstrap nonce is required to establish a session"
            )
        capability = derive_session_capability(bootstrap_nonce, derivation_key)
        attempt.active_session_id_hash = digest_session_capability(capability)
        db.flush()
        return SessionClaim(
            outcome=SessionOwnershipOutcome.CLAIMED,
            attempt_id=attempt.id,
            capability=capability,
            digest_persisted=True,
        )

    if not is_well_formed_digest(attempt.active_session_id_hash):
        # A row whose digest is unusable cannot authenticate anyone. Failing
        # closed keeps a corrupted row from becoming an open door.
        raise SessionClaimedError("Assessment attempt already has an active session")

    if not capability_matches_digest(
        presented_capability or "", attempt.active_session_id_hash
    ):
        # Issue #144 retry safety: before refusing, consider the one legitimate
        # case where a browser holds no capability for an attempt it did establish.
        # Its initial response was lost after the digest was persisted, so it has
        # the nonce it generated but never saw the capability. Re-deriving from
        # that nonce either reproduces the persisted digest, in which case this is
        # the same browser and it is handed the value again without any write, or
        # it does not, in which case this is a different browser and the refusal
        # below stands. The nonce alone cannot pass this test without the key.
        if bootstrap_nonce is not None and is_well_formed_bootstrap_nonce(
            bootstrap_nonce
        ):
            if not derivation_key:
                raise SessionBootstrapUnavailableError(
                    "Session capability derivation is not configured"
                )
            recovered = derive_session_capability(bootstrap_nonce, derivation_key)
            if capability_matches_digest(recovered, attempt.active_session_id_hash):
                return SessionClaim(
                    outcome=SessionOwnershipOutcome.REENTERED,
                    attempt_id=attempt.id,
                    capability=recovered,
                    digest_persisted=False,
                )
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")

    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        capability=None,
        digest_persisted=False,
    )


def recover_session_capability(
    db: Session,
    attempt_id: int,
    bootstrap_nonce: str | None,
    *,
    derivation_key: str | None,
    now_fn=None,
) -> SessionClaim:
    """Re-issue the capability to the same bootstrap identity, without writing.

    This is the answer to a lost initial response. The first call may have
    persisted the digest and then had its response dropped by the network, the
    proxy, or a closed tab. The browser that made that call holds no capability,
    and the attempt now looks owned to everyone, including its rightful owner.

    The recovery is possible only because the capability was derived rather than
    randomly minted: recomputing it from the same nonce and the same key yields
    the same value, so the digest already on the row is untouched and nothing is
    written. That is why this path is safe to expose to a retry.

    What it refuses, and why each refusal is the safe one:

    * An unowned attempt. Recovery re-issues; it never claims. If the attempt has
      no owner, there is no capability to recover and this call must not become a
      way to acquire one.
    * An attempt whose status or deadline makes it ineligible, by the same rules
      as ``reenter_session``.
    * A missing or malformed nonce. Without a nonce there is nothing to derive
      from, and the stored digest is not reversible.
    * A nonce whose derived capability does not match the persisted digest. That
      is a different browser, and it is refused and recorded exactly like any
      other blocked takeover. The refusal is the same uniform one, so it does not
      reveal that a session exists elsewhere.
    * A missing derivation key, as an operational error rather than a candidate
      one (``SessionBootstrapUnavailableError``), because the deployment is
      misconfigured and the candidate did nothing wrong.

    The nonce is not a credential. It is client-chosen and therefore guessable in
    the sense that any browser can pick the same value; the derivation key is what
    makes the derived capability unforgeable. Presenting a nonce proves nothing on
    its own, which is why the digest comparison still decides.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt resolved from the validated invitation.
        bootstrap_nonce: The nonce the browser used on its first call.
        derivation_key: The Backend-only derivation secret.
        now_fn: Injectable server clock for deterministic tests.

    Returns:
        A claim with ``outcome=REENTERED``, the recovered ``capability``, and
        ``digest_persisted=False``: the value is handed over again but the row is
        not touched.

    Raises:
        AttemptNotEligibleForReentryError: Missing, not ``In Progress``, or past
            its deadline.
        SessionCapabilityRejectedError: The attempt has no owner, or no usable
            nonce was supplied.
        SessionClaimedError: The derived capability does not match the persisted
            digest, so this is not the browser that established the session.
        SessionBootstrapUnavailableError: No derivation key is configured.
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

    if not is_well_formed_bootstrap_nonce(bootstrap_nonce):
        raise SessionCapabilityRejectedError(
            "This assessment has no active session to re-enter"
        )

    if not derivation_key:
        raise SessionBootstrapUnavailableError(
            "Session capability derivation is not configured"
        )

    capability = derive_session_capability(bootstrap_nonce, derivation_key)
    if not capability_matches_digest(capability, attempt.active_session_id_hash):
        _append_event(db, attempt.id, AttemptEventType.CONCURRENT_SESSION_BLOCKED, now)
        raise SessionClaimedError("Assessment attempt already has an active session")

    _append_event(db, attempt.id, AttemptEventType.REENTERED, now)
    return SessionClaim(
        outcome=SessionOwnershipOutcome.REENTERED,
        attempt_id=attempt.id,
        capability=capability,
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
    order, its position, and its answers are untouched, no new digest is written,
    and ``Reentered`` is recorded.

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

    _append_event(db, attempt.id, AttemptEventType.REENTERED, now)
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
