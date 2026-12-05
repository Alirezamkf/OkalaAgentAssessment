"""Issue #123: attempt question ordering service.

This module owns the one operation that assigns a randomized presentation
order to an assessment attempt: it reads the questions the invitation selected,
shuffles them once, and persists a one-based position for every assigned
question on ``attempt_question_orders``. After that, every repeated call
returns the persisted order unchanged.

What this service does
----------------------
* It reads only the invitation's selected questions, through
  ``ExamInvitationQuestion``, and only the exam-owned snapshots, through
  ``ExamQuestion``. It never reads the template tables or any bank-derived
  table: the candidate's content is the exam's own snapshot, and nothing else.
* It never reads ``ExamQuestionOption`` at all. Option order is stored on the
  snapshot rows and this service does not touch them, so the stored option
  order is preserved by construction, not by a rule that could be broken.
* It never reads or returns anything answer-shaped: no correctness flag, no
  score, no answer key. The returned rows carry only the question identity and
  its position. The option order check lives in the tests, not in a service
  return value.
* It never changes the attempt's lifecycle status, its clocks, or
  ``AssessmentAttempt.current_question_position``. Position zero is Issue
  #126's responsibility, and this module does not invent it.

Ordering policy
---------------
The randomized order is generated exactly once per attempt. The first call
generates and persists it; every later call, including re-entry, reads the
persisted rows and returns them unchanged. There is no re-shuffle path, so a
candidate who re-enters an attempt sees the questions they were already shown,
in the order they were already shown them.

Randomness is not a security boundary. ``random.SystemRandom`` is used so the
order does not depend on a globally seeded Mersenne twister and so repeated
process runs do not share a stream, but no part of this module treats the
order as a secret: the issue asks for a randomized presentation order, not an
unpredictable one, and nothing here claims otherwise.

Lock order
----------
The approved order is ``exam -> invitation -> attempt`` (Issue #120) and it is
mandatory here too, with no lock-order inversion: this service locks the exam
row, then the invitation row, then the attempt row, in that order, and nothing
else. It takes no lock on ``exam_questions``, ``exam_invitation_questions``,
or ``exam_question_options``: those rows are immutable snapshots (the exam's
content does not change after creation), and locking them would add a lock
class the approved order does not define.

The attempt lock is what makes the once-only guarantee hold under concurrency.
Two callers racing for the same attempt serialize on the attempt row: the
first generates and persists the order, the second sees the committed rows
under its lock and returns them unchanged. The database unique constraints on
``(attempt_id, position)`` and ``(attempt_id, exam_question_id)`` are the
backstop for a bug or a direct write outside this service; the lock is the
guarantee.

Transaction ownership
---------------------
This module does not own the transaction. It flushes and returns; the caller
commits or rolls back. It contains no ``commit()``, no ``rollback()``, and no
``begin()``, and a database error is propagated unchanged rather than
discarded here. That matches every candidate-lifecycle service it sits beside
(``assessment_startup_orchestration``, ``recording_session``,
``candidate_consent``). A caller rollback discards a generated order
entirely, which is what makes "no partial order persists" true at the database
level and not just in the returned value.

What "already ordered" means
----------------------------
The once-only rule is evaluated against the persisted rows, not against the
attempt status. An attempt whose order exists has an order, whatever its
status is, and the service returns it unchanged. An attempt with no persisted
order gets one generated. The service does not decide *when* an order may be
requested: that question belongs to the caller (a delivery gate that has not
been built yet). It decides only how an order is created, never replaced.
"""

import logging
import random
from dataclasses import dataclass
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.exam import Exam
from app.models.exam_invitation import ExamInvitation
from app.models.exam_invitation_question import ExamInvitationQuestion
from app.models.exam_question import ExamQuestion

logger = logging.getLogger(__name__)

__all__ = [
    "AttemptNotFoundError",
    "EmptySelectionError",
    "InconsistentAttemptRelationshipError",
    "InconsistentQuestionSnapshotError",
    "QuestionOrderingError",
    "ensure_question_order",
    "QuestionOrderEntry",
]


class QuestionOrderingError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AttemptNotFoundError(QuestionOrderingError):
    """No assessment attempt has the requested id."""


class InconsistentAttemptRelationshipError(QuestionOrderingError):
    """The attempt, its invitation, and its exam do not describe one another.

    A corrupt row rather than a candidate mistake. It fails closed instead of
    guessing which row is authoritative, matching the convention Issue #120
    uses for a mismatched attempt identity.
    """


class InconsistentQuestionSnapshotError(QuestionOrderingError):
    """A selected question is missing, or belongs to a different exam.

    ``ExamInvitationQuestion`` rows carry composite foreign keys that bind the
    selection to both the invitation's exam and the question's exam, so under
    a correctly migrated schema this cannot happen. It fails closed anyway:
    a selection that does not point at the exam's own snapshot is not a
    question this service may order.
    """


class EmptySelectionError(QuestionOrderingError):
    """The invitation selected no questions.

    An attempt with nothing selected has no order to generate. This is a
    domain refusal, not a silent success: returning an empty order would tell
    a caller the attempt is ready to present questions when it is not.
    """


@dataclass(frozen=True)
class QuestionOrderEntry:
    """One assigned question: its identity and its one-based position.

    Deliberately not an ORM object and deliberately answer-free: no score, no
    correctness flag, no options. This is the shape a presentation layer would
    consume, and it carries nothing a candidate must not receive.
    """

    exam_question_id: int
    position: int


@dataclass(frozen=True)
class _AttemptLocation:
    """The identifiers needed to acquire the locks, and nothing else.

    Not an ORM object: this is the result of the unlocked lookup, and no
    decision is made from it. Every check happens after the locks are taken
    and the rows are refreshed.
    """

    exam_id: int
    exam_invitation_id: int


def _locate_attempt(db: Session, attempt_id: int) -> _AttemptLocation:
    """Read the attempt's foreign keys without locking and without loading entities.

    A column-only select is used on purpose, matching Issue #120: loading the
    entity here would put an instance in the identity map that the later
    locked read has to overwrite.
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
    """Lock the exam row first, refreshing any instance already in the session."""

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
    concurrent change cannot leave the service deciding from rows that were
    never related.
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
            f"Attempt {attempt.id} changed its exam or invitation during ordering"
        )


def _persisted_order(db: Session, attempt_id: int) -> list[QuestionOrderEntry]:
    """The persisted order for one attempt, one-based and position-ordered.

    The existence check is a row count, not the list itself. A persisted order
    is complete by construction: every selected question is assigned exactly
    once, so any existing row means an order exists. Reading "are there rows"
    and reading "what are they" as one query would let a partial row set look
    like an order and be returned as if complete.
    """

    count = db.scalar(
        select(func.count())
        .select_from(AttemptQuestionOrder)
        .where(AttemptQuestionOrder.attempt_id == attempt_id)
    )
    if not count:
        return []

    rows = db.execute(
        select(AttemptQuestionOrder.exam_question_id, AttemptQuestionOrder.position)
        .where(AttemptQuestionOrder.attempt_id == attempt_id)
        .order_by(AttemptQuestionOrder.position)
    ).all()
    return [
        QuestionOrderEntry(exam_question_id=row.exam_question_id, position=row.position)
        for row in rows
    ]


def _selected_question_ids(db: Session, invitation_id: int) -> list[int]:
    """The ids of the questions this invitation selected, in selection order.

    Read directly from ``ExamInvitationQuestion``, which is the only source of
    an invitation's question subset. No template table and no bank table is
    consulted anywhere in this module.
    """

    rows = db.execute(
        select(ExamInvitationQuestion.exam_question_id)
        .where(ExamInvitationQuestion.exam_invitation_id == invitation_id)
        .order_by(ExamInvitationQuestion.id)
    ).all()
    return [row.exam_question_id for row in rows]


def _validated_selection(
    db: Session,
    *,
    exam: Exam,
    invitation: ExamInvitation,
    selected_ids: list[int],
) -> list[int]:
    """Every selected id must name an existing snapshot of the exam, once.

    This is the fail-closed guard on the snapshot invariant. Under the real
    schema the composite foreign keys already bind a selection to the exam's
    own question rows, so this check exists for the case where the constraint
    chain is bypassed or the schema is not yet migrated: a selection pointing
    anywhere else is refused rather than ordered.

    A selection that selects the same question twice would be a corrupt
    selection row, which the unique constraint forbids; it is refused too,
    because "each selected question exactly once" cannot be honored for a
    duplicate.

    The exam-ownership check is folded into the existence query: a selected id
    that does not name a question of *this* exam is exactly an id missing from
    the exam-scoped result, so one query proves both.
    """

    if not selected_ids:
        raise EmptySelectionError(
            f"Invitation {invitation.id} has selected no questions"
        )

    if len(set(selected_ids)) != len(selected_ids):
        raise InconsistentQuestionSnapshotError(
            f"Invitation {invitation.id} selects a question more than once"
        )

    existing = set(
        db.execute(
            select(ExamQuestion.id).where(
                ExamQuestion.id.in_(selected_ids),
                ExamQuestion.exam_id == exam.id,
            )
        )
        .scalars()
        .all()
    )

    missing = [question_id for question_id in selected_ids if question_id not in existing]
    if missing:
        raise InconsistentQuestionSnapshotError(
            "A selected question does not name an existing snapshot of the "
            f"attempt's exam (missing ids: {missing})"
        )

    return selected_ids


def _generate_positions(count: int) -> list[int]:
    """A random permutation of the one-based positions ``1..count``.

    Uses ``random.SystemRandom`` so the shuffle does not depend on global RNG
    state. The order is randomized, not secret (see the module note).
    """

    positions = list(range(1, count + 1))
    random.SystemRandom().shuffle(positions)
    return positions


def _generate_order(
    db: Session,
    *,
    attempt: AssessmentAttempt,
    invitation: ExamInvitation,
    selected_ids: list[int],
) -> list[QuestionOrderEntry]:
    """Persist one position for every selected question, then flush.

    The shuffle is applied to the question list, so every selected question is
    assigned exactly once and the positions are one-based by construction.
    The database unique constraints on ``(attempt_id, position)`` and
    ``(attempt_id, exam_question_id)`` make a duplicate insert impossible even
    if this function were called twice concurrently; the attempt lock taken
    earlier is what prevents that call from happening at all.
    """

    positions = _generate_positions(len(selected_ids))
    entries = [
        AttemptQuestionOrder(
            attempt_id=attempt.id,
            exam_invitation_id=invitation.id,
            exam_question_id=question_id,
            position=position,
        )
        for question_id, position in zip(selected_ids, positions, strict=True)
    ]
    db.add_all(entries)
    db.flush()
    # Returned in position order, not selection order: the persisted-read path
    # returns rows ordered by ``position``, and the public contract promises
    # the same ordering on every call, so the first call must not differ from
    # any repeated call. The persisted rows are untouched by this sort.
    return [
        QuestionOrderEntry(exam_question_id=entry.exam_question_id, position=entry.position)
        for entry in sorted(entries, key=lambda entry: entry.position)
    ]


def ensure_question_order(db: Session, attempt_id: int) -> list[QuestionOrderEntry]:
    """Generate and persist the randomized question order for one attempt.

    The caller owns the transaction. This function flushes but never commits
    and never rolls back: it has no ``commit()``, no ``rollback()``, and no
    ``begin()``. The caller decides whether the order is kept, and the caller
    is also the only thing that may discard a failed unit of work. A caller
    rollback leaves the attempt with no order at all, which is what makes
    "a failed order leaves no partial state" true at the database level.

    The order is generated exactly once. The first call for an attempt
    generates and persists it; every later call, including re-entry, returns
    the persisted order unchanged and writes nothing.

    Args:
        db: Caller-owned session. Flushed, never committed or rolled back.
        attempt_id: The attempt to order. It is the only identifier accepted;
            the invitation, exam, and questions are resolved from it, never
            supplied by the caller.

    Returns:
        The full order as one-based ``QuestionOrderEntry`` values, in position
        order. Generated and repeated calls return the same shape; a repeated
        call returns the persisted rows, never a fresh shuffle.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        InconsistentAttemptRelationshipError: The attempt, invitation, and
            exam do not describe one another.
        EmptySelectionError: The invitation selected no questions.
        InconsistentQuestionSnapshotError: A selected question does not name
            an existing snapshot of the attempt's exam.
        SQLAlchemyError: A database failure, propagated unchanged. The session
            is left in its failed state and the caller must roll it back; this
            service does not, because the transaction is not its to discard.
    """

    # Step 1: resolve the identifiers without locking. No decision is made
    # from this read; it only says which rows to lock.
    location = _locate_attempt(db, attempt_id)

    # Steps 2-4: the approved lock order, exam then invitation then attempt.
    # No other lock class is taken; the snapshot tables are immutable and the
    # attempt lock is what serializes generation.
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

    # Step 6: the once-only rule, evaluated against persisted rows. If an
    # order exists, return it unchanged and write nothing. This is the
    # re-entry path and the repeated-call path in one branch.
    existing = _persisted_order(db, attempt.id)
    if existing:
        logger.info(
            "attempt_question_order_reused attempt_id=%s questions=%s",
            attempt.id,
            len(existing),
        )
        return existing

    # Step 7: the invitation's selected questions, validated against the
    # exam's own snapshots. An empty selection is a refusal, not an empty
    # success: an attempt with nothing selected has no order to return.
    selected_ids = _selected_question_ids(db, invitation.id)
    validated = _validated_selection(db, exam=exam, invitation=invitation, selected_ids=selected_ids)

    # Step 8: generate once and persist. The caller commits.
    entries = _generate_order(
        db,
        attempt=attempt,
        invitation=invitation,
        selected_ids=validated,
    )

    logger.info(
        "attempt_question_order_generated attempt_id=%s exam_id=%s questions=%s",
        attempt.id,
        exam.id,
        len(entries),
    )
    return entries