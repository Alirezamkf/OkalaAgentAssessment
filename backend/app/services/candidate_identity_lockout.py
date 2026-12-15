"""Issue #90: invitation-scoped identity-verification lockout.

This module adds the PRD's failed-attempt policy on top of the Issue #88
verification service. It does not re-implement identity matching: it calls
``verify_candidate_identity`` and only decides what to persist afterwards.

Issue #96 adds one more thing to that "what to persist" step: the first
successful verification stamps ``identity_verified_at`` from the same server
clock, so a later request can tell from the database that identity was already
established. The lockout state and the verification record stay independent.

PRD rules enforced here
-----------------------
* FR-11 (page 7): five unsuccessful identity matches lock the link for fifteen
  minutes, and the invitation stays ``Not Started`` during that lock.
* Section 9 (page 12): an incorrect identity produces one generic no-match
  message; after five, the fifteen-minute lock applies.
* Section 11.3 item 3 (page 13): five *consecutive* errors lock the start.
* DD-07 (page 16): five identity errors begin the fifteen-minute lock.
* NFR-08 (page 13): no raw token, contact value, or counter is logged or
  returned.
* FR-15 (page 7) and section 5.2 (page 4): consent comes after identity, so a
  successful verification must leave a durable record (Issue #96).

"Consecutive" is what makes the reset rule well defined: only a successful match
breaks the run, so a success clears the counter and the lock.

Concurrency
-----------
The counter is read, incremented and written under a row lock on the specific
``ExamInvitation``. Two concurrent failures for one invitation therefore
serialize: the second transaction blocks on ``FOR UPDATE``, then re-reads the
committed counter instead of acting on its own stale copy. ``populate_existing``
is essential here: without it SQLAlchemy would return the already-loaded object
from the identity map with its stale ``failed_identity_attempts``, and the lock
would protect nothing.

``FOR UPDATE`` is a no-op on SQLite, so the SQLite suite proves the policy but
not the serialization. ``test_candidate_identity_lockout_postgres.py`` proves the
serialization against real PostgreSQL.

Transaction ownership
---------------------
The caller owns the transaction, matching ``exam_publication`` and the Issue #88
service. This module flushes but never commits or rolls back. The row lock is
held until the caller ends the transaction, which is what makes the
read-modify-write atomic; a caller that never commits neither persists the
counter nor releases the lock.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.exam_invitation import ExamInvitation
from app.schemas.candidate_identity_verification import (
    CandidateIdentityVerificationOutcome,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
)
from app.services.candidate_identity_verification import (
    IDENTITY_VERIFIABLE_OUTCOMES,
    CandidateIdentityVerificationResult,
    verify_candidate_identity,
)
from app.services.invitation_validation import validate_invitation_token

# FR-11 and DD-07: five consecutive unsuccessful matches trigger the lock.
IDENTITY_LOCKOUT_THRESHOLD = 5

# FR-11: the lock lasts fifteen minutes, i.e. exactly 900 seconds.
IDENTITY_LOCKOUT_DURATION_SECONDS = 900
IDENTITY_LOCKOUT_DURATION = timedelta(seconds=IDENTITY_LOCKOUT_DURATION_SECONDS)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp for comparison.

    SQLite drops ``tzinfo`` on round-trip while PostgreSQL preserves it, so a
    naive stored value is read as UTC. That matches how this service writes the
    expiry and how the rest of the codebase reads timestamptz columns.
    """

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class IdentityVerificationLockoutResult:
    """The public outcome plus the lockout state behind it.

    ``response`` is the only part safe to serialize. It reports ``Locked`` with
    the remaining duration while the invitation is locked, and the generic
    ``Mismatch`` otherwise. The lock is deliberately distinguishable from a
    wrong identifier so the Frontend can show the FR-11 guidance and stop
    accepting submissions; it still says nothing about which identifier was
    wrong, whether a candidate exists, or how many attempts were made.

    ``is_locked`` and ``locked_until`` are the internal lockout state, kept so
    callers can reason about it without re-reading the row. They are internal:
    never serialize them, never log them, and never include them in an error
    message. ``retry_after_seconds`` on the response is the only duration that
    crosses the boundary, and it is derived from the server clock.

    ``failed_attempts`` is the counter after this call, also internal. It exists
    for tests and for non-sensitive operational metrics; it must never reach a
    candidate-facing response.
    """

    response: CandidateIdentityVerificationResponse
    verification: CandidateIdentityVerificationResult
    is_locked: bool
    locked_until: datetime | None
    failed_attempts: int

    @property
    def verified(self) -> bool:
        """Whether the submitted contact details matched the resolved Candidate."""

        return self.verification.verified

    @property
    def identity_checked(self) -> bool:
        """Whether contact comparison ran, i.e. the invitation was usable."""

        return self.verification.identity_checked


def _mismatch() -> CandidateIdentityVerificationResponse:
    return CandidateIdentityVerificationResponse(
        outcome=CandidateIdentityVerificationOutcome.MISMATCH
    )


def _remaining_lock_seconds(locked_until: datetime, now: datetime) -> int:
    """Whole seconds left on an active lock, measured on the server clock.

    Rounded up so a sub-second remainder never reports ``0`` while the lock is
    still in force, and never negative. This is the only lockout duration that
    crosses the API boundary; the expiry timestamp itself stays internal.
    """

    remaining = (locked_until - now).total_seconds()
    return max(0, ceil(remaining))


def _locked(remaining_seconds: int) -> CandidateIdentityVerificationResponse:
    return CandidateIdentityVerificationResponse(
        outcome=CandidateIdentityVerificationOutcome.LOCKED,
        retry_after_seconds=remaining_seconds,
    )


def _lock_invitation(db: Session, invitation_id: int) -> ExamInvitation | None:
    """Select the invitation row and lock it for the rest of the transaction.

    ``populate_existing`` forces the loaded row to overwrite any stale attribute
    values already sitting in the session's identity map. Without it a second
    concurrent request would hold the lock but still read its own pre-lock copy
    of ``failed_identity_attempts``, and the threshold could be bypassed.

    ``FOR UPDATE`` is a no-op on SQLite; on PostgreSQL it serializes concurrent
    verification attempts for the same invitation.
    """

    return db.scalars(
        select(ExamInvitation)
        .where(ExamInvitation.id == invitation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def _active_lock(invitation: ExamInvitation, now: datetime) -> datetime | None:
    """Return the lock expiry if the invitation is currently locked, else None.

    A lock that has expired is not cleared here. Clearing it would be a write on
    a read path, and the counter is deliberately left intact so the threshold
    keeps holding after expiry (see the module note on the ambiguity).
    """

    locked_until = invitation.identity_locked_until
    if locked_until is None:
        return None

    expiry = _as_utc(locked_until)
    return expiry if now < expiry else None


def verify_candidate_identity_with_lockout(
    db: Session,
    request: CandidateIdentityVerificationRequest,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> IdentityVerificationLockoutResult:
    """Verify identity for one invitation, enforcing the FR-11 lockout policy.

    Order of operations, which is the contract:

    1. Resolve the invitation through the existing validation service.
    2. If the invitation is not usable (invalid token, not yet active, expired,
       cancelled, terminal attempt), return the generic mismatch and change
       nothing. PRD section 5.2 puts the link-window check before identity, so
       these are not identity failures and must not consume a guess.
    3. Lock the invitation row and re-read its counters under that lock.
    4. If the invitation is actively locked, reject with the generic mismatch
       without comparing contacts and without touching the counter.
    5. Otherwise compare through the Issue #88 service.
    6. On a match, clear the counter and the lock, and stamp
       ``identity_verified_at`` if it is still empty (Issue #96). On a mismatch,
       increment the counter and, at the threshold, set the lock expiry from the
       server clock. A mismatch never touches ``identity_verified_at``.
    7. Flush. The caller commits.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        request: The Issue #87 request contract.
        now_fn: Injectable server-side UTC clock, used for both the link-window
            decision and the lockout expiry so tests are deterministic.

    Returns:
        A result whose ``response`` is the generic outcome and whose lockout
        fields are internal-only.

    Raises:
        CandidateIdentityInputError: The submission is structurally unusable.
            Raised by the Issue #87 normalization before any state is read, so a
            malformed request never consumes a failed attempt.
    """

    now = _as_utc((now_fn or _utc_now)())
    clock = lambda: now  # noqa: E731 - single fixed instant for the whole call

    # Step 1: resolve through the existing service; no token logic is duplicated.
    validation = validate_invitation_token(db, request.token, now_fn=clock)

    # Step 2: an unusable invitation is not an identity failure.
    if (
        validation.outcome not in IDENTITY_VERIFIABLE_OUTCOMES
        or validation.invitation is None
    ):
        return IdentityVerificationLockoutResult(
            response=_mismatch(),
            verification=CandidateIdentityVerificationResult(
                response=_mismatch(), invitation=validation
            ),
            is_locked=False,
            locked_until=None,
            failed_attempts=0,
        )

    # Step 3: authoritative counters, under the row lock.
    invitation = _lock_invitation(db, validation.invitation.id)
    if invitation is None:
        # The invitation vanished between resolution and locking. Treat it as
        # unusable rather than inventing state.
        return IdentityVerificationLockoutResult(
            response=_mismatch(),
            verification=CandidateIdentityVerificationResult(
                response=_mismatch(), invitation=validation
            ),
            is_locked=False,
            locked_until=None,
            failed_attempts=0,
        )

    # Step 4: an active lock rejects everything, including correct credentials.
    # The counter is not touched: a rejected request must not extend the lock.
    active_lock = _active_lock(invitation, now)
    if active_lock is not None:
        return IdentityVerificationLockoutResult(
            response=_locked(_remaining_lock_seconds(active_lock, now)),
            verification=CandidateIdentityVerificationResult(
                response=_mismatch(), invitation=validation
            ),
            is_locked=True,
            locked_until=active_lock,
            failed_attempts=invitation.failed_identity_attempts,
        )

    # Step 5: compare through Issue #88. It re-resolves the token inside this
    # same locked transaction, so the comparison cannot see a different row.
    verification = verify_candidate_identity(db, request, now_fn=clock)

    if not verification.identity_checked:
        # Defensive: the invitation was usable a moment ago under this lock. If
        # it is not now, do not mutate lockout state on the strength of it.
        return IdentityVerificationLockoutResult(
            response=verification.response,
            verification=verification,
            is_locked=False,
            locked_until=None,
            failed_attempts=invitation.failed_identity_attempts,
        )

    # Step 6: apply the policy.
    if verification.verified:
        # A success breaks the run of consecutive failures (FR-11, section 11.3).
        invitation.failed_identity_attempts = 0
        invitation.identity_locked_until = None
        locked_until = None
        # Issue #96: record the first successful verification only. A later
        # success must not move the timestamp, because it is the historical fact
        # that identity was established, not a "last seen" value.
        if invitation.identity_verified_at is None:
            invitation.identity_verified_at = now
    else:
        attempts = invitation.failed_identity_attempts + 1
        invitation.failed_identity_attempts = attempts
        # Issue #96: a failed attempt never sets, clears, or moves the
        # verification timestamp. It is deliberately absent from this branch, so
        # a failure after an earlier success leaves the record intact.
        if attempts >= IDENTITY_LOCKOUT_THRESHOLD:
            locked_until = now + IDENTITY_LOCKOUT_DURATION
            invitation.identity_locked_until = locked_until
        else:
            locked_until = None

    # Step 7: flush only. The caller owns the commit.
    db.flush()

    # The attempt that reaches the threshold starts the lock, so its response is
    # the lockout itself with the full duration, not a bare mismatch. Earlier
    # failures stay the generic mismatch.
    response = (
        _locked(_remaining_lock_seconds(locked_until, now))
        if locked_until is not None
        else verification.response
    )

    return IdentityVerificationLockoutResult(
        response=response,
        verification=verification,
        is_locked=locked_until is not None,
        locked_until=locked_until,
        failed_attempts=invitation.failed_identity_attempts,
    )
