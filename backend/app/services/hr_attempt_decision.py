"""HR attempt decision service (Issue #161).

This module owns the one write that records an HR administrator's decision on an
assessment attempt: ``hr_decision``, ``hr_decided_by_id``, and
``hr_decision_updated_at``, always together. Like every other service in
``app/services/``, it does not own the transaction: it flushes and returns the
ORM object, and the caller commits after it returns successfully.

The governing PRD rule
----------------------
**FR-30** (page 10) - an HR decision is recordable only for ``Submitted``,
``Timed Out``, and ``Interrupted``. ``Not Started``, ``In Progress``, and
``Cancelled`` stay "not recorded". That sentence is the whole eligibility
contract, and it is the same sentence ``exam_cancellation`` cites when it
explains that cancelling an exam never touches ``hr_decision``.

The three recordable statuses are named here as
``ELIGIBLE_ATTEMPT_STATUSES`` rather than reused from another module.
``exam_cancellation.CANCELLABLE_ATTEMPT_STATUSES`` is the complement and answers
a different question ("which attempts may still be moved to ``Cancelled``"), and
``invitation_validation.TERMINAL_ATTEMPT_STATUSES`` includes ``Cancelled``, which
this service must refuse. Sharing either set would conflate three predicates the
PRD keeps separate.

The decision value set
----------------------
``HRDecision`` has four members and only three are decisions a human makes:
``Accepted``, ``Rejected``, and ``Needs Review``. ``Unset`` is the column's
initial state, not a decision, so it is refused as a new value. Accepting it
would let a caller clear a recorded decision through a path whose contract is
"record a decision", and it would also produce the ``Unset`` row shape the
``ck_assessment_attempts_hr_decision_consistency`` constraint reserves for an
attempt that was never decided.

``RECORDABLE_HR_DECISIONS`` is that three-member set. A value outside it is
refused before the database is touched, so a rejected request writes nothing.

The decision is the latest decision, not a history
--------------------------------------------------
Issue #161 asks for the latest decision to be replaced, and explicitly not for a
decision history table or log. This service therefore overwrites the three
columns in place. There is no append, no audit row, and no event: the attempt
event contract in ``app.models.attempt_event`` lists twelve approved types and
none represents a decision, so inventing one here would put an unapproved value
in a column the rest of the system validates against.

Repeating a decision is a real update
-------------------------------------
Recording the same decision twice still writes all three columns and moves
``hr_decision_updated_at`` forward. That is deliberately unlike
``exam_cancellation``'s idempotent no-op: there the repeat asks for a state the
row is already in, while here the timestamp means "when this decision was last
set by this administrator", and a second administrator confirming the same
outcome is a different fact from the first one. Suppressing the write would
leave the earlier administrator's id and instant standing for a decision that
was in fact re-taken.

What this service deliberately does not do
------------------------------------------
* It does not read or consider the official score, ``max_score``, the event log,
  recording completeness, or any AI summary. FR-30 makes the decision an HR
  judgement; deriving or adjusting it from those inputs is out of scope, and no
  query here touches them.
* It does not change the attempt's status, ``completed_at``, ``deadline_at``, or
  either score column. The decision is metadata about an attempt that has already
  ended; it is not a lifecycle transition.
* It does not authorize beyond the authenticated identity it is handed. The
  caller authenticates, and ``require_hr_decision_access`` is the single place a
  narrower role rule would go if the product ever restricts who may decide.
* It does not own the transaction. It flushes and returns; the caller commits or
  rolls back.
* It does not expose an API route, a request or response schema, or any frontend
  contract. Issue #162 owns the endpoint.

Administrator identity
----------------------
``hr_decided_by_id`` is written from ``actor.hr_user.id``, which the session
dependency resolved from persisted server-side state. The function signature has
no parameter for an administrator id, so a caller cannot supply one even by
accident, and no request field is read here. The ``users`` foreign key on
``hr_decided_by_id`` is the second guarantee: an identity that does not exist
cannot be stored, and the resulting ``IntegrityError`` surfaces as the database
failure it is rather than being repaired with a guessed id.

Server time
-----------
``hr_decision_updated_at`` is generated here from the server clock, following
the project's UTC convention (``datetime.now(timezone.utc)``), and is never
accepted from the caller. ``now_fn`` exists so tests can pin the instant; the
default is the current UTC instant. The clock is read once, after the row lock,
so the instant cannot be captured while another transaction still holds the row,
and one reading serves the single stamp this call writes.

Concurrency
-----------
The attempt row is selected ``FOR UPDATE`` before the status is read and before
anything is written, and the read carries ``populate_existing`` so the locked row
is re-read rather than taken from the identity map. On PostgreSQL a concurrent
decision for the same attempt therefore serializes behind this one and the last
committed write wins, which is what "latest decision" means. SQLite ignores
``FOR UPDATE``, so the SQLite suite verifies behaviour and the locking form of
the statement, not the PostgreSQL guarantee: no test in this repository
demonstrates row-lock serialization against a real server.

Transaction and partial state
-----------------------------
The three decision columns are set on one ORM instance and written by one
``UPDATE``, so a single flush either writes all three or none of them. That is
also what the ``ck_assessment_attempts_hr_decision_consistency`` constraint
enforces at the database level: a decision without an administrator and an
instant, or an administrator and instant without a decision, cannot be stored.

On any ``SQLAlchemyError`` -- the row-lock read, the flush, or the constraint --
the session is rolled back before the original exception is re-raised unchanged,
which is the convention ``exam_publication``, ``exam_update``, and
``exam_template_creation`` already follow. The rollback discards the caller's
pending work as well, and that is the accepted trade: this service is one unit of
work, and a caller that wants to keep unrelated pending changes must commit them
before calling it. Domain errors are raised before any mutation and are not
``SQLAlchemyError``, so they pass through without a rollback and leave the
session exactly as the caller had it.
"""

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.domain.hr_roles import HRRole
from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus, HRDecision
from app.services.user_session import AuthenticatedHR

__all__ = [
    "ELIGIBLE_ATTEMPT_STATUSES",
    "RECORDABLE_HR_DECISIONS",
    "HRAttemptDecisionAuthorizationError",
    "HRAttemptDecisionError",
    "HRAttemptDecisionIneligibleStatusError",
    "HRAttemptDecisionInvalidDecisionError",
    "HRAttemptDecisionNotFoundError",
    "record_hr_decision",
    "require_hr_decision_access",
]

logger = logging.getLogger(__name__)


class HRAttemptDecisionError(Exception):
    """Base class for every failure this service reports as a domain error."""


class HRAttemptDecisionAuthorizationError(HRAttemptDecisionError):
    """The authenticated identity may not record a decision."""


class HRAttemptDecisionNotFoundError(HRAttemptDecisionError):
    """No assessment attempt has the requested id."""


class HRAttemptDecisionIneligibleStatusError(HRAttemptDecisionError):
    """FR-30 does not allow a decision on an attempt in this status.

    Carries the status that was found, so a caller can report it without a second
    read. The value is one of the six lifecycle statuses and is not sensitive.
    """

    def __init__(self, message: str, *, current_status: AttemptStatus) -> None:
        super().__init__(message)
        self.current_status = current_status


class HRAttemptDecisionInvalidDecisionError(HRAttemptDecisionError):
    """The requested value is not a decision an administrator may record.

    Raised for ``Unset``, for an unknown value, and for anything that is not an
    ``HRDecision`` member or its exact persisted value.
    """


#: FR-30 (page 10): the only three attempt statuses that accept a decision. The
#: other three -- ``Not Started``, ``In Progress``, and ``Cancelled`` -- stay
#: "not recorded".
ELIGIBLE_ATTEMPT_STATUSES = frozenset(
    {
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    }
)

#: The three values an administrator may record. ``Unset`` is the column's
#: initial state, not a decision, and is deliberately absent.
RECORDABLE_HR_DECISIONS = frozenset(
    {
        HRDecision.ACCEPTED,
        HRDecision.REJECTED,
        HRDecision.NEEDS_REVIEW,
    }
)

#: Every persisted HR role may decide, per the Issue #37 reading of the PRD role
#: table: the single generic "HR Admin" role stands for the assessment
#: permissions of all three persisted roles. The set is named rather than inlined
#: so a narrower rule has one place to change.
HR_DECISION_ROLES = frozenset(
    {HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT}
)


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset; SQLite drops ``tzinfo`` on the way out. This
    service always writes UTC, so a naive value is attached to UTC rather than
    guessed at, and an aware value is normalized to UTC so both backends store
    the same instant.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _actor_role(actor: AuthenticatedHR) -> HRRole:
    """Return the actor's persisted role, failing closed on anything unusable.

    The role is read from the authenticated identity the session dependency
    resolved from persisted state. It is never taken from a request body, a
    header, or a caller-supplied string, so a client cannot promote itself by
    naming a role.
    """

    role = getattr(actor, "role", None)
    if not isinstance(role, HRRole):
        raise HRAttemptDecisionAuthorizationError(
            "authenticated role is not usable"
        )
    return role


def require_hr_decision_access(actor: AuthenticatedHR) -> HRRole:
    """Require an authenticated HR identity that may record a decision.

    Every persisted HR role is permitted. The check still exists and still fails
    closed: an identity whose role cannot be resolved to an ``HRRole`` is refused
    rather than treated as authorized by default. A ``TechnicalSupport`` session
    never reaches here -- ``get_authenticated_hr`` refuses it at authentication --
    and a forged identity carrying that role string is refused by this function.
    """

    role = _actor_role(actor)
    if role not in HR_DECISION_ROLES:
        raise HRAttemptDecisionAuthorizationError(
            "recording an HR decision is not permitted"
        )
    return role


def _actor_id(actor: AuthenticatedHR) -> int:
    """Return the authenticated administrator's persisted id, or fail closed.

    This is the only place the administrator id is read, and it is read from the
    server-side identity rather than from any argument a caller could supply.
    """

    hr_user = getattr(actor, "hr_user", None)
    user_id = getattr(hr_user, "id", None)
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise HRAttemptDecisionAuthorizationError(
            "authenticated identity has no usable account id"
        )
    return user_id


def _coerce_decision(decision: object) -> HRDecision:
    """Accept an ``HRDecision`` member or its exact persisted value, and nothing else.

    A string is accepted only when it is exactly one of the stored values, which
    is how a schema-validated payload reaches this service. ``Unset`` is refused
    even though it is a real member, because it is not a decision. The coercion
    mirrors ``exam_attempt_listing._coerce_status`` so both services treat the
    enum/value boundary the same way.
    """

    if isinstance(decision, HRDecision):
        resolved = decision
    elif isinstance(decision, str):
        try:
            resolved = HRDecision(decision)
        except ValueError:
            raise HRAttemptDecisionInvalidDecisionError(
                f"{decision!r} is not an HR decision"
            ) from None
    else:
        raise HRAttemptDecisionInvalidDecisionError(
            "decision must be an HRDecision value"
        )

    if resolved not in RECORDABLE_HR_DECISIONS:
        raise HRAttemptDecisionInvalidDecisionError(
            f"{resolved.value!r} is not a recordable HR decision"
        )
    return resolved


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt | None:
    """Lock one attempt row and return it as committed at lock time.

    The read happens after the lock is granted, so the returned status is the one
    a concurrent writer committed, not the one this transaction may have seen
    earlier. That ordering is what keeps a decision from being recorded against a
    status that has since changed.

    ``populate_existing`` is required, not optional: without it SQLAlchemy hands
    back the identity-map copy, so an attempt the caller had already loaded would
    be re-read as its pre-lock status even though the row is now locked, and the
    lock would protect a row nobody re-read.

    ``FOR UPDATE`` is a no-op on SQLite, which the SQLite suite runs on, so the
    suite cannot observe the lock doing anything. On PostgreSQL the clause is what
    is expected to serialize two decisions for the same attempt. That is the
    design, not a measured result.
    """

    return db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()


def record_hr_decision(
    db: Session,
    actor: AuthenticatedHR,
    *,
    attempt_id: int,
    decision: HRDecision | str,
    now_fn: Callable[[], datetime] | None = None,
) -> AssessmentAttempt:
    """Record or replace the latest HR decision on one assessment attempt.

    The caller owns the transaction: this function flushes but never commits, so
    the caller decides whether the decision is kept, and a caller that rolls back
    discards all three columns as one unit.

    The order of operations is the contract:

    1. Authorize the authenticated identity and resolve the administrator id from
       it. No argument supplies an administrator id.
    2. Validate the requested decision against ``RECORDABLE_HR_DECISIONS``.
    3. Lock the attempt row ``FOR UPDATE`` and re-read it.
    4. Reject a missing attempt.
    5. Reject a status outside ``ELIGIBLE_ATTEMPT_STATUSES`` (FR-30).
    6. Read the server clock once, after the lock.
    7. Write ``hr_decision``, ``hr_decided_by_id``, and ``hr_decision_updated_at``
       together, then flush.

    Steps 1 and 2 run before the database is touched, so a refused request never
    holds a row lock and never writes anything. Steps 3 to 7 sit inside one
    ``SQLAlchemyError`` handler, because a failure at the lock read or the flush
    leaves the session in a failed transaction and both need the same
    rollback-and-re-raise treatment.

    Args:
        db: Caller-owned session. Not committed by this function.
        actor: The authenticated HR identity resolved from server-side state. Its
            ``hr_user.id`` is the administrator recorded on the attempt.
        attempt_id: Persistent identifier of the attempt to decide.
        decision: One of ``Accepted``, ``Rejected``, or ``Needs Review``, as an
            ``HRDecision`` member or its exact persisted value. ``Unset`` is
            refused.
        now_fn: Injectable server-side UTC clock, for deterministic tests. The
            instant is read once, after the row lock, and is the value written to
            ``hr_decision_updated_at``.

    Returns:
        The updated, flushed ``AssessmentAttempt`` with the three decision columns
        set and every other column unchanged.

    Raises:
        HRAttemptDecisionAuthorizationError: The identity is not a usable HR
            identity, or it carries no usable account id.
        HRAttemptDecisionInvalidDecisionError: The value is not a recordable
            decision, including ``Unset``.
        HRAttemptDecisionNotFoundError: No attempt has that id. Nothing was
            mutated.
        HRAttemptDecisionIneligibleStatusError: The attempt is ``Not Started``,
            ``In Progress``, or ``Cancelled``. Nothing was mutated.
        SQLAlchemyError: A database failure at the row-lock read or the flush,
            re-raised unchanged after the session is rolled back. The rollback
            also discards the caller's pending work, which is why this call is
            expected to be its own unit of work.
    """

    # Steps 1 and 2: authorization and value validation, both before the database
    # is touched. A refused request therefore holds no lock and writes nothing.
    require_hr_decision_access(actor)
    decided_by_id = _actor_id(actor)
    resolved_decision = _coerce_decision(decision)

    clock = now_fn or _utc_now

    try:
        # Step 3: the row lock, taken before the status is read so the decision
        # cannot be made against a status that changes underneath it.
        attempt = _lock_attempt(db, attempt_id)

        # Step 4: a missing attempt is refused with nothing written.
        if attempt is None:
            logger.info(
                "hr_decision_rejected attempt_id=%s reason=attempt_not_found",
                attempt_id,
            )
            raise HRAttemptDecisionNotFoundError(
                f"Assessment attempt {attempt_id} does not exist"
            )

        # Step 5: FR-30. Only an attempt that has ended in one of the three
        # reviewable ways accepts a decision. The status is read from the locked
        # row, so a concurrent timeout or interruption is visible here.
        if attempt.status not in ELIGIBLE_ATTEMPT_STATUSES:
            logger.info(
                "hr_decision_rejected attempt_id=%s reason=ineligible_status status=%s",
                attempt_id,
                attempt.status.value,
            )
            raise HRAttemptDecisionIneligibleStatusError(
                f"Assessment attempt {attempt_id} is {attempt.status.value} and "
                "cannot receive an HR decision",
                current_status=attempt.status,
            )

        # Step 6: one clock reading, after the lock, serving the one stamp below.
        now = _as_utc(clock())

        # Step 7: all three columns together, then one flush. A single UPDATE
        # writes them as one row state, and the consistency check constraint
        # rejects any combination that is not all three.
        attempt.hr_decision = resolved_decision
        attempt.hr_decided_by_id = decided_by_id
        attempt.hr_decision_updated_at = now
        db.flush()
    except SQLAlchemyError:
        # The caller must not treat the session as holding a partially applied
        # decision, so the failed unit of work is discarded before re-raising.
        # The log line carries the attempt id and a fixed reason only: no SQL, no
        # bound parameters, no driver message.
        db.rollback()
        logger.warning(
            "hr_decision_failed attempt_id=%s reason=database_error", attempt_id
        )
        raise

    logger.info(
        "hr_decision_recorded attempt_id=%s hr_decided_by_id=%s decision=%s",
        attempt_id,
        decided_by_id,
        resolved_decision.value,
    )
    return attempt
