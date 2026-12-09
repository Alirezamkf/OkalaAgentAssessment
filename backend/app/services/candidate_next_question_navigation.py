"""Issue #130: candidate next-question navigation service (FR-05, FR-06, FR-17, FR-22, FR-23).

Scope
-----
This service advances one ``In Progress`` attempt from the question it is
currently on to the next question in its own persisted order. It resolves the
attempt through the validated invitation token, reads the position the server
already recorded, and moves that position forward by exactly one. It does not
expose an endpoint, does not save or read an answer (Issue #128), does not
deliver question content (Issue #124), does not submit or end the attempt
(Issue #133), and does not compute a score (Issue #135).

Authority
---------
* FR-05 (page 6): the question order is randomized once per attempt and then
  fixed. This service never generates, reshuffles, or re-derives an order; it
  reads the ``AttemptQuestionOrder`` rows the attempt already owns.
* FR-06 (page 6): after the candidate confirms "Next", the previous question does
  not reopen. The position only ever increases, so a position the candidate has
  left is unreachable from here.
* FR-17 (page 8): the current question and the remaining time are presented from
  backend-authoritative state. The position this service writes is that state;
  the client never supplies one.
* FR-19 (page 8): answers are saved when the option is selected, not on "Next".
  Navigation therefore never writes, moves, or deletes a ``CandidateAnswer`` row,
  and a navigation that failed cannot lose an answer that was already saved.
* FR-22 (page 8): a terminal attempt accepts no further answer changes, and for
  the same reason it accepts no further navigation. Only ``In Progress`` advances.
* FR-23 (page 8): while a recording source is down the timer and the acceptance
  of new answers stop. Navigation is gated on the same authority, so a candidate
  cannot move forward while the exam is paused. The 120-second cumulative
  recording budget is one attempt-wide allowance shared by webcam and
  screen-sharing. Internet connectivity is not part of that pause (Issue #313).

Why the token, and never a caller-supplied identifier
----------------------------------------------------
The invitation token is the only credential, exactly as in the identity, consent,
start, current-question, and answer-save services. The candidate, exam, and
attempt are reached strictly through it, so a caller cannot aim an advance at an
attempt it chose. No attempt id, position, or question id is accepted as input.

Why the position comes from persisted state
-------------------------------------------
``AssessmentAttempt.current_question_position`` is the authority for where the
candidate is (Issue #126), and ``AttemptQuestionOrder`` is the authority for what
sits at each position. The next position is therefore ``position + 1`` computed
from the persisted value, never from a count of answers, a client hint, or a live
question-bank read. The question bank and the exam template are never consulted:
an attempt's questions are its own immutable snapshots, and the order rows are
the only record of which snapshot sits where.

Concurrency: why a row lock is not enough, and what is used instead
------------------------------------------------------------------
A row lock serializes two requests but does not make them idempotent. Two
requests that are serialized still each read the position, and the second reads
the value the first just wrote, so it advances again. A lock alone would let a
duplicated "Next" skip a question.

The advance is therefore a compare-and-swap: a single conditional ``UPDATE``
whose predicate includes the position that was read, so the database applies it
only if the row still holds that exact position.

The position used in that predicate is captured *before* any lock is taken. This
is the part that makes the compare-and-swap real rather than decorative. If the
position were read after the invitation and attempt locks were acquired, a
competing request would block on the lock, then re-read the position the winner
had just committed, and its predicate would match the new value: it would advance
a second time and the guard would never fire. Capturing the position from an
unlocked read first means both requests hold the same pre-race value, so exactly
one predicate can match and the other matches no row.

Because the predicate names the captured position and the assignment writes
``captured + 1``, the position can only ever move by exactly one from a value
this service actually observed. That is what prevents both double advancement and
question skipping.

The captured position is immutable for the rest of the call. It is deliberately
never replaced by a re-read after the locks are taken, because that re-read is
precisely what would turn a losing race into a second successful advance.

What this deliberately does not claim
-------------------------------------
Compare-and-swap makes a *concurrent* duplicate safe. It does not make a
*sequential* retry safe: a client that resends "Next" after the first request
committed will read the new position and legitimately advance again, because from
the server's side that is a second, valid navigation and not a duplicate. Closing
that gap needs something this issue does not provide: either a persisted
idempotency key on the request, which is a new database contract, or a
client-supplied expected position used as a precondition, which is new product
behavior. Neither is invented here. The residual risk is reported rather than
papered over with a mechanism that would look like protection without being it.

Transaction ownership
---------------------
The caller owns the transaction. This service executes its statements and
returns; it never calls ``commit()``, ``rollback()``, or ``begin()``. The
conditional ``UPDATE`` is executed immediately by the database rather than being
queued for a later flush, so there is no pending ORM change left behind on
return. A caller that rolls back after a refusal discards nothing, because a
refused navigation has written nothing.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_interruption import get_interruption_state

logger = logging.getLogger(__name__)

__all__ = [
    "CandidateNavigationError",
    "ConcurrentNavigationError",
    "CurrentQuestionUnavailableError",
    "InvalidCurrentPositionError",
    "NavigationNotPermittedError",
    "NavigationResult",
    "NextQuestionUnavailableError",
    "navigate_to_next_question",
]


class CandidateNavigationError(Exception):
    """Base class for every failure this service raises as a domain error."""


class NavigationNotPermittedError(CandidateNavigationError):
    """The attempt cannot navigate right now.

    Raised for an attempt that is not ``In Progress`` and for one that is
    ``In Progress`` but currently paused by an open interruption. Both are
    lifecycle refusals: the attempt is not transitioned, the position is not
    written, and the candidate stays on the question they were already shown.
    """


class InvalidCurrentPositionError(CandidateNavigationError):
    """The attempt has no usable persisted current question position.

    ``current_question_position`` is nullable and constrained to ``NULL`` or a
    positive integer. A ``NULL`` value means the candidate has never been placed
    on a question, and there is then no "next" to move to. The service refuses
    rather than assuming position 1, because assuming would let a candidate skip
    a question the server never recorded as seen.
    """


class CurrentQuestionUnavailableError(CandidateNavigationError):
    """The attempt's persisted order has no question at its current position.

    A running attempt whose position does not resolve is inconsistent: the
    position is the authority for where the candidate is, and the order is the
    authority for what is there. Failing closed keeps navigation from stepping
    off a position the attempt never assigned.
    """


class NextQuestionUnavailableError(CandidateNavigationError):
    """The attempt is already on the final question of its persisted order.

    There is no position after the last one, so there is nothing to advance to.
    The refusal writes nothing, which is what keeps an attempt at the end of its
    order from being pushed past it into a position no question occupies.
    """


class ConcurrentNavigationError(CandidateNavigationError):
    """Another navigation advanced this attempt first.

    The conditional update matched no row, which means the persisted position was
    no longer the one this call read. Exactly one of two racing requests lands;
    this is the one that did not. Nothing is written and the candidate stays where
    the winning request put them.
    """


@dataclass(frozen=True)
class NavigationResult:
    """The outcome of one successful advance.

    ``position`` is the position the candidate is now on, read back from the
    database after the write rather than assumed. ``is_final`` reports whether
    that position is the last one in the attempt's order, which is the only thing
    a client needs in order to decide between "Next" and "Submit".

    No question text, option, answer, correctness flag, score, or invitation token
    is carried here. Question content is Issue #124's contract, and this result is
    a navigation receipt only.
    """

    attempt_id: int
    position: int
    is_final: bool


def _utc_now() -> datetime:
    """The server clock, in UTC. Injectable so tests can pin it."""

    return datetime.now(timezone.utc)


def _resolve_attempt(
    db: Session,
    token: object,
    now_fn: Callable[[], datetime],
) -> AssessmentAttempt:
    """Validate the token under a lock and return its ``In Progress`` attempt.

    The invitation lock is taken here, before the attempt lock, which is the
    approved order used by the answer-save service. ``for_update=True`` is
    required rather than optional because this caller makes a write decision from
    the outcome.

    Deadline and link-window enforcement are Issue #85's, reached through this
    call: a running attempt past its own deadline, an expired invitation, and a
    cancelled exam are all refused there and are not re-derived here.

    Every refusal that could reveal whether a candidate or an exam exists is
    reported as the same generic error, so the message never distinguishes an
    unknown token from an ineligible one.
    """

    result = validate_invitation_token(db, token, now_fn=now_fn, for_update=True)

    if result.outcome is not InvitationValidationOutcome.IN_PROGRESS:
        raise NavigationNotPermittedError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    attempt = result.attempt
    if attempt is None:
        # Defensive: an IN_PROGRESS outcome is only produced for a resolved
        # attempt, so this cannot happen through the validation service.
        raise NavigationNotPermittedError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    return attempt


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refreshing any instance already in the session.

    The row lock serializes concurrent navigations for the same attempt. It is
    taken before the status and position are read, so what this service decides on
    is the locked row and cannot change underneath it.

    ``populate_existing`` is required because the attempt was already loaded by
    the invitation validation step; without it SQLAlchemy would hand back the
    identity-map copy and the lock would protect a row nobody re-read.
    """

    attempt = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if attempt is None:
        raise NavigationNotPermittedError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    return attempt


def _assert_navigation_permitted(db: Session, attempt: AssessmentAttempt) -> None:
    """Refuse an attempt that cannot navigate, for either reason.

    Two independent gates, because neither subsumes the other:

    * the status must be ``In Progress``, which refuses every terminal state;
    * no **recording** source may currently be unavailable, which refuses the
      in-budget window FR-23 (page 8) says must stop acceptance of new answers.

    An open Internet outage is deliberately not a gate. A request that has reached
    the backend proves the client is currently connected, so a still-open
    historical ``NetworkDisconnected`` event must not block navigation after
    reconnection (Issue #313; Section 8, page 11).

    The interruption read is Issue #140's own read-only state function, so this
    service never re-derives the budget, the open intervals, or the event pairing.
    A candidate therefore cannot advance while the exam is paused, regardless of
    what the client's Next button is doing.
    """

    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise NavigationNotPermittedError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; "
            "navigation is only permitted while an attempt is In Progress"
        )

    state = get_interruption_state(db, attempt.id)
    if state.recording_paused:
        raise NavigationNotPermittedError(
            f"Assessment attempt {attempt.id} is paused by an active recording "
            "interruption"
        )


def _capture_position(db: Session, attempt_id: int) -> int:
    """Read the attempt's current position before any lock is taken.

    This value is the compare-and-swap predicate. It must be read *before* the
    invitation and attempt locks are acquired, because a competing request that
    blocked on those locks would otherwise re-read the position the winner had
    just committed and its predicate would match the new value, advancing a second
    time.

    The read is a single column select: no entity is loaded, so nothing is put in
    the identity map and the later locked read still refreshes the instance. It is
    intentionally not ``FOR UPDATE``, because a lock here would serialize the read
    and destroy the staleness this value exists to preserve.

    Reading the position for an attempt id that came from a validated token is not
    a disclosure: the id is resolved from the credential, never from the caller,
    and nothing is returned to the client from this function.
    """

    position = db.execute(
        select(AssessmentAttempt.current_question_position).where(
            AssessmentAttempt.id == attempt_id
        )
    ).scalar_one_or_none()

    if position is None or position < 1:
        raise InvalidCurrentPositionError(
            f"Assessment attempt {attempt_id} has no persisted current question position"
        )
    return position


def _read_question_at(db: Session, attempt_id: int, position: int) -> int | None:
    """The question id the attempt's own order assigns to this position.

    The lookup is a composite equality on the attempt and the position, so no
    other attempt's order is reachable through it. ``None`` means the order does
    not cover this position, which the caller interprets as "there is nothing
    here" rather than falling back to a neighbouring row.
    """

    return db.execute(
        select(AttemptQuestionOrder.exam_question_id).where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.position == position,
        )
    ).scalar_one_or_none()


def _advance_position(db: Session, attempt_id: int, from_position: int) -> bool:
    """Move the attempt from ``from_position`` to ``from_position + 1``, or report a loss.

    This is the compare-and-swap that makes concurrent advancement safe. The
    predicate names the position this call read, and the assignment writes exactly
    one more than it, so the statement can only land if the row still holds the
    value that was observed and can only move the position by one step.

    ``status`` is part of the predicate as well, so an attempt that reached a
    terminal state between the gate and the write cannot be advanced by a stale
    request.

    ``synchronize_session=False`` keeps SQLAlchemy from trying to reconcile the
    identity map with a statement it cannot model; the caller refreshes the
    instance afterwards instead.

    Returns:
        ``True`` if this call performed the advance, ``False`` if the predicate
        matched no row, which means another navigation won the race.
    """

    result = db.execute(
        update(AssessmentAttempt)
        .where(
            AssessmentAttempt.id == attempt_id,
            AssessmentAttempt.current_question_position == from_position,
            AssessmentAttempt.status == AttemptStatus.IN_PROGRESS,
        )
        .values(current_question_position=from_position + 1)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


def navigate_to_next_question(
    db: Session,
    token: object,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> NavigationResult:
    """Advance an ``In Progress`` attempt by exactly one persisted position.

    The caller owns the transaction: this function executes its statements and
    returns, and never commits, rolls back, or begins one.

    Args:
        db: Caller-owned session.
        token: The raw invitation bearer token. It is the only credential, and no
            attempt, position, or question identifier is accepted as an
            alternative.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        A ``NavigationResult`` naming the position the candidate is now on and
        whether it is the final one. No question content, answer, or score.

    Raises:
        NavigationNotPermittedError: The invitation does not resolve to an
            ``In Progress`` attempt, or the attempt is paused by an open
            interruption.
        InvalidCurrentPositionError: The attempt has no persisted current
            question position.
        CurrentQuestionUnavailableError: The attempt's order has no question at
            its current position.
        NextQuestionUnavailableError: The attempt is already on the final
            question, so there is no next position to move to.
        ConcurrentNavigationError: Another navigation advanced the attempt first.
    """

    clock = now_fn or _utc_now

    # Step 1: an unlocked resolution, purely to learn which attempt this token
    # names. It takes no lock, so it cannot serialize against a competing request
    # and cannot make this call observe that request's committed position. Its
    # outcome is not trusted for eligibility: the locked validation in step 3 is
    # the authoritative one, and it gates everything below.
    preliminary = validate_invitation_token(db, token, now_fn=clock, for_update=False)
    if preliminary.outcome is not InvitationValidationOutcome.IN_PROGRESS:
        raise NavigationNotPermittedError(
            "The invitation does not resolve to an attempt that is In Progress"
        )
    if preliminary.attempt is None:
        # Defensive: an IN_PROGRESS outcome is only produced for a resolved
        # attempt, so this cannot happen through the validation service.
        raise NavigationNotPermittedError(
            "The invitation does not resolve to an attempt that is In Progress"
        )

    # Step 2: capture the position before any lock is taken. This is the immutable
    # compare-and-swap predicate. Reading it after the locks would let a competing
    # request re-read the winner's committed position and advance again.
    from_position = _capture_position(db, preliminary.attempt.id)

    # Step 3: the authoritative, locked resolution. Lock order stays
    # invitation -> attempt, exactly as Issue #85 and the answer-save service do.
    resolved = _resolve_attempt(db, token, clock)
    attempt = _lock_attempt(db, resolved.id)

    # The locked read must still name the attempt whose position was captured. A
    # different attempt would make the captured value meaningless, so it fails
    # closed rather than comparing against a position from another row.
    if attempt.id != preliminary.attempt.id:
        raise ConcurrentNavigationError(
            "The invitation resolved to a different attempt while navigating"
        )

    # Step 4: both eligibility gates, before anything about the order is read.
    _assert_navigation_permitted(db, attempt)

    # Step 5: the captured position must resolve, and so must the one after it.
    # Both checks use the captured value, so they describe the transition this
    # call is attempting rather than whatever the row holds by now.
    if _read_question_at(db, attempt.id, from_position) is None:
        raise CurrentQuestionUnavailableError(
            f"Assessment attempt {attempt.id} has no question at position {from_position}"
        )

    # This is the final-question refusal, and it is unchanged: there is no
    # position after the last one, so nothing is written and the attempt stays
    # exactly where it is.
    if _read_question_at(db, attempt.id, from_position + 1) is None:
        raise NextQuestionUnavailableError(
            f"Assessment attempt {attempt.id} is on its final question at "
            f"position {from_position}"
        )

    # Step 6: the compare-and-swap, against the position captured before the
    # locks. If another request advanced this attempt in the meantime, the row no
    # longer holds that value, the update matches nothing, and this call refuses
    # instead of advancing a second time.
    if not _advance_position(db, attempt.id, from_position):
        raise ConcurrentNavigationError(
            f"Assessment attempt {attempt.id} was advanced by another request"
        )

    # Step 7: read the position back rather than trusting the arithmetic. The
    # update ran with synchronize_session=False, so the identity map still holds
    # the pre-update value until it is refreshed.
    db.refresh(attempt)
    current = attempt.current_question_position
    if current is None or current < 1:
        # Defensive: the update wrote a positive integer, so this cannot happen
        # through the statement above.
        raise InvalidCurrentPositionError(
            f"Assessment attempt {attempt.id} has no persisted current question position"
        )

    is_final = _read_question_at(db, attempt.id, current + 1) is None

    logger.info(
        "candidate_navigated_to_next_question attempt_id=%s from_position=%s "
        "to_position=%s is_final=%s",
        attempt.id,
        from_position,
        current,
        is_final,
    )

    return NavigationResult(
        attempt_id=attempt.id,
        position=current,
        is_final=is_final,
    )
