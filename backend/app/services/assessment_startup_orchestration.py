"""Issue #120: assessment startup orchestration service.

This module owns the one operation that turns a prepared ``Not Started`` attempt
into a running one. It is the only writer of ``AssessmentAttempt.status`` and the
only place ``started_at`` and ``deadline_at`` are ever assigned.

What this service does
----------------------
Read persisted readiness, evaluate the gate, activate the attempt. That is the
whole responsibility, and it is deliberately narrower than the word
"orchestration" suggests:

* It does **not** initialize capture. Issue #116 creates a ``Pending`` metadata
  row; only a capture event can drive a source to ``Recording``, and browser
  capture is out of scope for this issue. A service that pretended to initialize
  would be inventing a state it cannot produce.
* It does **not** stop, fail, or delete a source. A source that reached
  ``Recording`` is left exactly as it is, including when the other source blocks
  startup. Teardown policy is an open product decision (see the contract
  document), and this service does not decide it by acting.
* It does **not** write an ``AttemptEvent``. FR-14 requires a failed start to be
  recorded, but the approved event vocabulary has no value for a pre-start
  recording failure and ``AttemptEventType`` is a PostgreSQL native enum, so
  representing it needs a migration this issue is not authorized to add. The
  failure is reported faithfully in the result and the gap is documented rather
  than papered over with a misused event type.
* It does **not** deliver a question. ``first_question_available`` states whether
  the gate passed; fetching the question belongs to a later issue.

Context resolution
------------------
The approved contract (Issue #112) gives the orchestration an ``attempt_id`` and
nothing else: no token, no candidate id, no client-asserted readiness. There is
no approved service that resolves an attempt id through the token-based Issue #85
interface, so this module resolves the identifiers itself and then applies Issue
#85's *eligibility rules* through the shared
:func:`app.services.invitation_validation.evaluate_invitation_eligibility`. The
rules live in one place; only the entry point differs. Duplicating them here
would let the token path and the attempt path disagree about whether the same
invitation may be used.

Lock order
----------
The approved order is ``exam -> invitation -> attempt`` and it is mandatory. It
is taken for every call, including a resumed one, so no path can skip it.

The exam lock is not decoration. ``app.services.exam_update`` refuses a duration
change only once an attempt has entered ``In Progress``, and this service's own
transition is the *last* step of its transaction. Without the exam lock an
``update_exam`` could read "no attempt has started", commit a new
``duration_minutes``, and this service would then derive a deadline from a
duration it read before that commit. ``exam_update``'s own module note asks for
exactly this: the attempt-start operation must acquire the same exam-row lock
before transitioning an attempt to ``In Progress``.

Cancellation is the other writer of this pair. Issue #154 added
``app.services.exam_cancellation.cancel_exam()``, which writes
``ExamStatus.CANCELLED`` and ``AttemptStatus.CANCELLED`` after taking the exam row
``FOR UPDATE`` first and then each open attempt in ascending ``id`` order. That is
a subsequence of the order above, so the two transactions serialize rather than
race, and neither can deadlock against the other. The guarantee holds only while
every cancellation writer keeps taking the exam lock first.

Transaction ownership
---------------------
This module does not own the transaction. It flushes and returns; the caller
commits or rolls back. It contains no ``commit()``, no ``rollback()``, and no
``begin()``, and a database error is propagated unchanged rather than discarded
here. That matches the candidate-lifecycle services it sits between
(``candidate_assessment_attempt_preparation``, ``recording_session``,
``candidate_consent``, ``invitation_validation``), all of which state the same
rule: the caller owns the transaction.

Rolling back here would be worse than merely inconsistent. The activation is the
last step of the caller's unit of work, so a service-level rollback would discard
whatever the caller had already staged in that same transaction, and it would
leave the caller unable to tell how much of its own work had been thrown away. A
caller that rolls back discards the activation entirely, which is what makes "a
failed startup leaves the attempt unchanged" true at the database level and not
just in the returned value.

The authoritative clock
-----------------------
The server instant is captured **after** all three rows are locked and
revalidated, not on entry. A lock wait can be arbitrarily long, so a timestamp
taken before it would be stale by the time the decision is made: an invitation
could be judged usable at a time that has since passed its expiry, and
``started_at`` would predate the lock by the length of the wait. One instant is
captured after the locks and used for the invitation window, the identity
lockout, ``started_at``, and the deadline, so the eligibility decision and the
clock cannot disagree.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_consent import CandidateConsent
from app.models.exam import Exam, ExamStatus
from app.models.exam_invitation import ExamInvitation
from app.models.recording_metadata import RecordingMetadata
from app.schemas.assessment_startup_orchestration import (
    REQUIRED_RECORDING_SOURCES,
    StartupContext,
    StartupInput,
    StartupOutcome,
    StartupResult,
    StartupSourceReadiness,
    derive_deadline,
    derive_startup_outcome,
    derive_startup_prerequisite,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import (
    evaluate_invitation_eligibility,
    identity_lock_is_active,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AttemptNotFoundError",
    "InconsistentAttemptRelationshipError",
    "InconsistentAttemptTimingError",
    "StartupOrchestrationError",
    "start_assessment",
]


class StartupOrchestrationError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AttemptNotFoundError(StartupOrchestrationError):
    """No assessment attempt has the requested id."""


class InconsistentAttemptRelationshipError(StartupOrchestrationError):
    """The attempt, its invitation, and its exam do not describe one another.

    This is a corrupt row rather than a candidate mistake. It fails closed
    instead of guessing which of the three is authoritative, matching the
    convention Issue #85 already uses for a mismatched attempt identity.
    """


class InconsistentAttemptTimingError(StartupOrchestrationError):
    """An ``In Progress`` attempt is missing its start or its deadline.

    Section 5.3 makes the server deadline the authority for the end of a running
    attempt and FR-17 makes the server start time the authority for its
    beginning. A running row missing either cannot be resumed, because returning
    it as ``Resumed`` would hand the candidate a timer with nothing behind it.
    """


class InconsistentCurrentPositionError(StartupOrchestrationError):
    """An ``In Progress`` attempt has an invalid or missing current position.

    Issue #126 makes ``current_question_position`` the authoritative cursor for
    a running attempt. A row that is ``In Progress`` without a positive
    position cannot have delivered its first question, so resuming it would
    report a state the row does not have. Like a missing clock, this fails
    closed instead of silently repairing the value: choosing a position here
    would be a guess about what the candidate has already answered.
    """


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Normalize a stored timestamp for comparison and for the result contract.

    SQLite drops ``tzinfo`` on round-trip; PostgreSQL preserves it. A naive
    stored value is interpreted as UTC, matching how every service writes it.
    ``StartupResult`` refuses a naive timestamp, so this is also what keeps a
    resumed result constructible on SQLite.
    """

    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class _AttemptLocation:
    """The identifiers needed to acquire the locks, and nothing else.

    It is deliberately not an ORM object: this is the result of the unlocked
    lookup, and holding an entity from it would invite a decision made on stale
    state. Every eligibility and timing decision is made after the locks are
    taken and the rows are refreshed.
    """

    exam_id: int
    exam_invitation_id: int


def _locate_attempt(db: Session, attempt_id: int) -> _AttemptLocation:
    """Read the attempt's foreign keys without locking and without loading entities.

    A column-only select is used on purpose. Loading the ``AssessmentAttempt``
    here would put an instance in the identity map that the later locked read has
    to overwrite, and the whole point of the lock order is that no decision is
    made from an object read before the lock.
    """

    row = db.execute(
        select(
            AssessmentAttempt.exam_id,
            AssessmentAttempt.exam_invitation_id,
        ).where(AssessmentAttempt.id == attempt_id)
    ).one_or_none()

    if row is None:
        raise AttemptNotFoundError(f"Assessment attempt {attempt_id} does not exist")

    return _AttemptLocation(
        exam_id=row.exam_id,
        exam_invitation_id=row.exam_invitation_id,
    )


def _lock_exam(db: Session, exam_id: int) -> Exam:
    """Lock the exam row first, refreshing any instance already in the session.

    ``populate_existing`` is required, not optional: without it SQLAlchemy
    returns the already-loaded object with its stale attributes, so a
    ``duration_minutes`` committed by another transaction would be invisible and
    the deadline would be derived from the old value even though the row is
    locked.
    """

    exam = db.scalars(
        select(Exam)
        .where(Exam.id == exam_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if exam is None:
        raise InconsistentAttemptRelationshipError(
            f"Exam {exam_id} referenced by the attempt does not exist"
        )
    return exam


def _lock_invitation(db: Session, invitation_id: int) -> ExamInvitation:
    """Lock the invitation row second, refreshing the loaded instance."""

    invitation = db.scalars(
        select(ExamInvitation)
        .where(ExamInvitation.id == invitation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if invitation is None:
        raise InconsistentAttemptRelationshipError(
            f"Exam invitation {invitation_id} referenced by the attempt does not exist"
        )
    return invitation


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock the attempt row third, refreshing the loaded instance."""

    attempt = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if attempt is None:
        raise AttemptNotFoundError(f"Assessment attempt {attempt_id} does not exist")
    return attempt


def _assert_consistent(
    *,
    exam: Exam,
    invitation: ExamInvitation,
    attempt: AssessmentAttempt,
    location: _AttemptLocation,
) -> None:
    """Revalidate the relationships against the refreshed, locked rows.

    The identifiers used to acquire the locks came from an unlocked read. This
    is the check that the rows actually still describe one attempt, so a
    concurrent change cannot leave the service deciding from a mix of rows that
    were never related.
    """

    if invitation.exam_id != exam.id:
        raise InconsistentAttemptRelationshipError(
            f"Invitation {invitation.id} does not belong to exam {exam.id}"
        )
    if attempt.exam_invitation_id != invitation.id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} does not belong to invitation {invitation.id}"
        )
    if attempt.exam_id != exam.id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} does not belong to exam {exam.id}"
        )
    if attempt.candidate_id != invitation.candidate_id:
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} and invitation {invitation.id} name different candidates"
        )
    if (
        invitation.id != location.exam_invitation_id
        or exam.id != location.exam_id
    ):
        raise InconsistentAttemptRelationshipError(
            f"Attempt {attempt.id} changed its exam or invitation during startup"
        )


def _read_source_readiness(
    db: Session,
    attempt_id: int,
) -> dict[str, StartupSourceReadiness]:
    """Read both sources' persisted readiness while the attempt lock is held.

    The rows are read directly rather than through Issue #116's ``get_session``,
    because that function is read-only by design and takes no lock. Reading it
    here would let a source change status between the readiness decision and the
    activation, which is exactly the window the attempt lock exists to close.

    A missing row maps to ``Missing`` and is distinct from a ``Pending`` row:
    both block startup, but only ``Missing`` means initialization never created
    the row.
    """

    rows = db.scalars(
        select(RecordingMetadata).where(RecordingMetadata.attempt_id == attempt_id)
    ).all()

    persisted = {row.source: row.status for row in rows}

    readiness: dict[str, StartupSourceReadiness] = {}
    for source in REQUIRED_RECORDING_SOURCES:
        readiness[source] = StartupSourceReadiness.from_recording_status(
            persisted.get(source)
        )
    return readiness


def _has_consent(db: Session, invitation_id: int) -> bool:
    """Whether one positive consent row exists for the invitation.

    One row covers both webcam and screen (FR-15, section 5.2 step 4). The
    wording and version are not needed to decide startup; the row's existence is
    the acceptance.
    """

    return (
        db.scalar(
            select(CandidateConsent.id).where(
                CandidateConsent.exam_invitation_id == invitation_id
            )
        )
        is not None
    )


def _invitation_usable(
    *,
    invitation: ExamInvitation,
    exam: Exam,
    attempt: AssessmentAttempt,
    now: datetime,
) -> bool:
    """Whether Issue #85's rules plus the identity lockout permit a start.

    Two shared rules, in the order Issue #110 already applies them: the
    eligibility evaluation, then the active identity lockout. The lockout is a
    current block on *starting*, so it is applied only on the not-yet-started
    path; an ``In Progress`` attempt is never blocked by it, which is why the
    caller reaches this function only for a ``Not Started`` attempt.
    """

    outcome = evaluate_invitation_eligibility(
        invitation=invitation,
        exam=exam,
        attempt=attempt,
        now=now,
    )
    if outcome is not InvitationValidationOutcome.ELIGIBLE:
        return False
    return not identity_lock_is_active(invitation, now)


def start_assessment(
    db: Session,
    attempt_id: int,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> StartupResult:
    """Evaluate the startup gate for one attempt and activate it if it passes.

    The caller owns the transaction. This function flushes but never commits and
    never rolls back: it has no ``commit()``, no ``rollback()``, and no
    ``begin()``. The route decides whether the activation is kept, and the route
    is also the only thing that may discard a failed unit of work. A caller
    rollback leaves the attempt exactly as it was.

    The authoritative server instant is captured *after* all three rows are
    locked and revalidated, not before. A lock wait can be arbitrarily long, so a
    timestamp taken on entry would be stale by the time the decision is made:
    an invitation could be judged usable using a time that has since passed its
    expiry, and ``started_at`` would predate the lock by the length of the wait.
    One instant is captured after the locks and used for every check and for the
    activation, so the eligibility decision and the clock cannot disagree.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The prepared attempt from Issue #110. It is the only
            identifier accepted; the invitation, candidate, and exam are
            resolved from it, never supplied by the caller.
        now_fn: Injectable server-side UTC clock for deterministic tests. The
            default is the real server clock, and no client value is ever
            accepted in its place (FR-17, DD-25). It is called exactly once, and
            only after the locks are held.

    Returns:
        The approved ``StartupResult``. ``Started`` carries the new clock;
        ``Resumed`` carries the existing one unchanged; every failure carries no
        clock and leaves the attempt untouched.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        InconsistentAttemptRelationshipError: The attempt, invitation, and exam
            do not describe one another.
        InconsistentAttemptTimingError: The attempt is ``In Progress`` but is
            missing its start or its deadline.
        SQLAlchemyError: A database failure, propagated unchanged. The session is
            left in its failed state and the caller must roll it back; this
            service does not, because the transaction is not its to discard.
    """

    # Step 1: resolve the identifiers without locking. No decision is made from
    # this read; it only says which rows to lock.
    location = _locate_attempt(db, attempt_id)

    # Steps 2-4: the approved lock order, exam then invitation then attempt.
    exam = _lock_exam(db, location.exam_id)
    invitation = _lock_invitation(db, location.exam_invitation_id)
    attempt = _lock_attempt(db, attempt_id)

    # Step 5: the locked rows must still describe one attempt.
    _assert_consistent(
        exam=exam,
        invitation=invitation,
        attempt=attempt,
        location=location,
    )

    # Step 6: the authoritative server instant, captured once, now that every
    # row is locked and revalidated. Every later check and the activation use
    # this single value, so a lock wait cannot make the decision and the clock
    # disagree. It is deliberately not captured on entry: a timestamp taken
    # before a long lock wait would judge the invitation at a time that has
    # already passed and would backdate ``started_at`` by the length of the wait.
    now = _as_utc((now_fn or _utc_now)())

    # Step 7: the prerequisites. The exam's own status is read from the
    # locked row, and the duration used for the deadline is read from the
    # same locked row below, so an update cannot slip between them.
    exam_published = exam.status is ExamStatus.PUBLISHED

    # The invitation rules are only meaningful for a start. An In Progress
    # attempt short-circuits to Resumed in the approved contract before any
    # prerequisite is consulted, and a terminal attempt is Not Startable, so
    # neither path may be re-gated here.
    if attempt.status is AttemptStatus.NOT_STARTED:
        invitation_usable = _invitation_usable(
            invitation=invitation,
            exam=exam,
            attempt=attempt,
            now=now,
        )
        identity_verified = invitation.identity_verified_at is not None
        consent_accepted = _has_consent(db, invitation.id)
    else:
        # Not consulted on these paths: ``derive_startup_outcome``
        # short-circuits ``In Progress`` to ``RESUMED`` and every other status
        # to ``NOT_STARTABLE`` before it reads a single prerequisite, so the
        # value below cannot change the outcome. It is set to ``True`` as an
        # explicit non-assertion rather than by evaluating the invitation
        # rules, because those rules answer "may a new start begin?" and
        # would report ``IN_PROGRESS`` or ``TERMINAL_ATTEMPT`` for these rows
        # — neither of which is a usability verdict. Re-gating a resumed or
        # terminal attempt here would contradict section 5.3.
        invitation_usable = True
        identity_verified = invitation.identity_verified_at is not None
        consent_accepted = _has_consent(db, invitation.id)

    context = StartupContext(
        exam_id=exam.id,
        exam_duration_minutes=exam.duration_minutes,
        exam_published=exam_published,
        invitation_usable=invitation_usable,
        identity_verified=identity_verified,
        consent_accepted=consent_accepted,
    )

    # Steps 8-9: readiness from persisted rows, read under the attempt lock.
    readiness = _read_source_readiness(db, attempt.id)
    startup_input = StartupInput(
        attempt_id=attempt.id,
        webcam_readiness=readiness["webcam"],
        screen_readiness=readiness["screen"],
    )

    outcome = derive_startup_outcome(
        startup_input,
        context,
        attempt_status=attempt.status,
    )

    if outcome is StartupOutcome.STARTED:
        # Issue #126: the complete persisted question order exists before the
        # attempt activates. A failure here (empty selection, corrupt
        # snapshot) propagates before any activation write, so the attempt
        # stays Not Started with a NULL position and the caller's transaction
        # decides what to do next.
        _ensure_question_order(db, attempt=attempt)
        return _activate(
            db,
            attempt=attempt,
            exam=exam,
            started_at=now,
        )

    if outcome is StartupOutcome.RESUMED:
        return _resumed(db, attempt)

    if outcome is StartupOutcome.NOT_STARTABLE:
        logger.info(
            "assessment_startup_rejected attempt_id=%s reason=not_startable status=%s",
            attempt.id,
            attempt.status.value,
        )
        return StartupResult(
            outcome=outcome,
            attempt_id=attempt.id,
            status=attempt.status,
        )

    if outcome is StartupOutcome.PREREQUISITE_NOT_MET:
        prerequisite = derive_startup_prerequisite(context)
        logger.info(
            "assessment_startup_rejected attempt_id=%s reason=prerequisite prerequisite=%s",
            attempt.id,
            prerequisite.value if prerequisite is not None else "unknown",
        )
        return StartupResult(
            outcome=outcome,
            attempt_id=attempt.id,
            status=attempt.status,
            prerequisite=prerequisite,
        )

    # The three recording outcomes. The attempt is untouched: no clock, no
    # status change, and no source is stopped, failed, or deleted.
    logger.info(
        "assessment_startup_rejected attempt_id=%s reason=%s sources=%s",
        attempt.id,
        outcome.value,
        ",".join(startup_input.not_ready_sources),
    )
    return StartupResult(
        outcome=outcome,
        attempt_id=attempt.id,
        status=attempt.status,
        not_ready_sources=startup_input.not_ready_sources,
    )


def _ensure_question_order(
    db: Session,
    *,
    attempt: AssessmentAttempt,
) -> None:
    """Persist the attempt's question order through Issue #123's service.

    Called only on the ``Started`` path, after the gates and before the
    activation writes. The order must exist before the candidate has a current
    position, because the position names a question *in that order*. The service
    is idempotent: an order that already exists is returned unchanged, so a
    crashed-and-retried activation cannot reshuffle a running attempt's order.

    Its errors are the corrupt-row cases. They propagate unchanged, exactly like
    ``SQLAlchemyError`` above: the caller owns the transaction and decides
    whether to discard it. Nothing has been written yet on this path, so a
    propagation leaves the attempt ``Not Started`` and position ``NULL``.
    """

    # Imported inside the function so the startup gate stays independent of the
    # ordering module's import cost and failure mode: a start that will be
    # refused never pays for it.
    from app.services.attempt_question_ordering import ensure_question_order

    ensure_question_order(db, attempt.id)


def _activate(
    db: Session,
    *,
    attempt: AssessmentAttempt,
    exam: Exam,
    started_at: datetime,
) -> StartupResult:
    """Set the clock and the status together, then flush.

    All three assignments happen in one flush, so the row cannot be observed
    with a start but no deadline, or with ``In Progress`` but no clock. The
    database does not enforce that pairing (see the contract document), so this
    function is the invariant's only guard and the tests assert it directly.

    The duration is read from the locked exam row, which is what makes the
    deadline immune to a concurrent ``update_exam``.
    """

    deadline_at = derive_deadline(started_at, exam.duration_minutes)

    attempt.started_at = started_at
    attempt.deadline_at = deadline_at
    # Issue #126: the authoritative current question position is part of the
    # activation. It is written in the same flush, so the row cannot be
    # observed In Progress with a clock but no position. The value is always 1:
    # the candidate begins at the first question of the attempt's persisted
    # order, and only the ordering service (Issue #123) decides what sits there.
    attempt.current_question_position = 1
    attempt.status = AttemptStatus.IN_PROGRESS
    db.flush()

    logger.info(
        "assessment_startup_started attempt_id=%s exam_id=%s duration_minutes=%s",
        attempt.id,
        exam.id,
        exam.duration_minutes,
    )

    return StartupResult(
        outcome=StartupOutcome.STARTED,
        attempt_id=attempt.id,
        status=AttemptStatus.IN_PROGRESS,
        started_at=started_at,
        deadline_at=deadline_at,
        first_question_available=True,
    )


def _position_has_a_persisted_question(db: Session, attempt: AssessmentAttempt) -> bool:
    """True when the attempt's own order has a row at the stored position.

    The position is only meaningful against the persisted order: it names a
    question *in that order*. A position past the last row (or sitting in a
    gap, if the rows were ever corrupted between the unique constraints) has no
    question behind it, so the running row is inconsistent.

    The exact ``(attempt_id, position)`` row is checked rather than a count,
    because a count would not notice a gap. The read is scoped to this attempt
    through the attempt's own foreign key, never to template or bank data.
    """

    return db.execute(
        select(AttemptQuestionOrder.id).where(
            AttemptQuestionOrder.attempt_id == attempt.id,
            AttemptQuestionOrder.position == attempt.current_question_position,
        )
    ).first() is not None


def _resumed(db: Session, attempt: AssessmentAttempt) -> StartupResult:
    """Return the existing clock unchanged for an already running attempt.

    Nothing is written. Re-entry never resets the remaining time (section 5.3),
    and a repeated request must not move either timestamp, so the persisted
    values are returned exactly as they are stored.

    A running attempt missing either timestamp is corrupt, not resumable. It
    fails closed rather than returning a ``Resumed`` result that claims a clock
    the row does not have.

    The same rule applies to the current question position (Issue #126): it
    must be present, positive, and backed by an exact row of the attempt's
    persisted question order. A position with no question behind it cannot
    deliver the candidate's current question, so the attempt fails closed
    rather than being resumed into an invalid candidate state. Nothing is reset,
    clamped, or repaired here.
    """

    if attempt.started_at is None or attempt.deadline_at is None:
        raise InconsistentAttemptTimingError(
            f"Assessment attempt {attempt.id} is In Progress without a complete clock"
        )

    # Issue #126: the position is part of the running row's integrity. A
    # resumed attempt keeps its stored position untouched; a missing or
    # non-positive value is corrupt, not a reason to reset to 1.
    if attempt.current_question_position is None or attempt.current_question_position < 1:
        raise InconsistentCurrentPositionError(
            f"Assessment attempt {attempt.id} is In Progress without a valid "
            f"current question position"
        )

    # The position must name a real question of the attempt's persisted order.
    if not _position_has_a_persisted_question(db, attempt):
        raise InconsistentCurrentPositionError(
            f"Assessment attempt {attempt.id} has current question position "
            f"{attempt.current_question_position} with no persisted question-order row"
        )

    logger.info("assessment_startup_resumed attempt_id=%s", attempt.id)

    return StartupResult(
        outcome=StartupOutcome.RESUMED,
        attempt_id=attempt.id,
        status=AttemptStatus.IN_PROGRESS,
        started_at=_as_utc(attempt.started_at),
        deadline_at=_as_utc(attempt.deadline_at),
        first_question_available=True,
    )
