"""Issue #135: official assessment score calculation (FR-25, FR-28).

Scope
-----
This service computes and persists the two score columns of one assessment
attempt, and nothing else. It does not transition the attempt, does not decide
whether the attempt should end, does not read or write recording data, does not
expose an endpoint, and does not build any candidate-facing or HR-facing payload.
Submission orchestration belongs to Issue #136, timeout processing to Issue #137,
and the candidate-facing score display is explicitly out of scope.

The two columns are computed from two different sources, which is the whole point
of FR-25 and FR-28:

* ``official_score`` — from the immutable question snapshot **assigned to this
  attempt** (``AttemptQuestionOrder`` joined to ``ExamQuestion``), awarding a
  question's weight only when the candidate selected that question's correct
  option.
* ``max_score`` — from **all exam-owned question snapshots** belonging to the
  attempt's exam, regardless of which of them this attempt was assigned.

Neither source is the reusable question/template bank.

Authority
---------
* FR-25 (page 9): after a terminal status other than ``Cancelled``, the score is
  the sum of the weights of the questions whose correct option was selected. A
  wrong option and an unanswered question score zero. No negative score exists.
  ``Cancelled`` has no score.
* FR-28 (page 9): the total score is empty for ``Not Started``, ``In Progress``,
  and ``Cancelled``; the maximum score is the sum of the weights of the exam's
  questions.
* Section 6.2 (page 9) and the lifecycle constraints on page 14: only
  ``Submitted``, ``Timed Out``, and ``Interrupted`` are eligible.

Eligibility
-----------
The eligible set is exactly ``Submitted``, ``Timed Out``, and ``Interrupted``, and
the refused set is exactly ``Not Started``, ``In Progress``, and ``Cancelled``.
The two sets are complements, so the service refuses by naming the statuses it
accepts rather than by enumerating the ones it rejects; a future status value
cannot silently become scorable. ``ELIGIBLE_STATUSES`` mirrors the constant of the
same name in ``exam_score_statistics`` (Issue #46), which reads the value this
service writes, so the writer and the reader cannot drift apart.

A refused status is a lifecycle refusal, not a data error: the attempt is not
transitioned, not activated, and not treated as a request to change any state.

Why the snapshot, and never the question bank
---------------------------------------------
The score is computed from ``AttemptQuestionOrder`` joined to ``ExamQuestion``:
the exam-owned copies that were published and assigned to this attempt. The
reusable ``ExamTemplate``/``ExamTemplateQuestion``/``ExamTemplateQuestionOption``
tables are never read. The composite foreign keys on ``AttemptQuestionOrder``
bind each order row to the attempt's own invitation and to that invitation's
selected exam questions, so the assigned set is a closed snapshot by
construction. A later edit to a template therefore cannot change a published
result, which is what FR-25's "after a terminal status" rule requires.

The weight is ``ExamQuestion.score``. There is no HR override field on the
snapshot and none is invented: the issue's "effective score stored in the
snapshot, including any HR override applied at assignment time" describes the
copy made at publication, and ``ExamQuestion.score`` is that copy. It is an
``Integer`` with ``ck_exam_questions_score_positive``, so a weight is always a
positive whole number.

Arithmetic
----------
Every weight is an integer, and the sum is accumulated in ``Decimal`` rather than
``int`` or ``float`` so the value handed to a ``Numeric(10, 2)`` column is exact
by construction. Floating point is never involved, so no rounding rule has to be
invented to explain a score.

A question can only earn its weight when the candidate's selection is a real
option of that same question and that option is the correct one. The check is
written as "a selection exists, a correct option exists, and they are the same
row", so the three failure shapes all fall through to zero:

* no ``CandidateAnswer`` row at all (unanswered);
* a row whose ``selected_option_id`` is ``NULL`` (explicitly cleared);
* a selection of any option that is not this question's correct option.

An option identifier belonging to a *different* question can never earn points
here, because an option row belongs to exactly one question and the comparison is
against this question's own correct option. The composite foreign key
``fk_candidate_answers_selected_option_exam_question`` refuses such a row in a
migrated schema; the comparison refuses it independently, so a row that slipped
past an unenforced foreign key still cannot earn a point.

Because every award is either the question's positive weight or zero, and the
sum is over a finite set of assigned questions, a negative score is not
representable. No clamp is applied, because a clamp would hide a bug rather than
prevent one.

Maximum score
-------------
``max_score`` is the sum of the weights of **every question belonging to the
attempt's exam**, which is FR-28 read literally: «بیشینه نمره: جمع بارم سؤال‌های
آزمون» — the sum of the exam's question weights. It is deliberately *not* the sum
over the attempt's assigned subset.

The distinction is real. ``CandidateInvitationRequest.exam_question_ids`` is a
minimum-one list with no requirement that it cover the exam, and
``candidate_registration`` calls it an "HR-selected question subset", so an
invitation can legitimately carry fewer questions than the exam holds. For such
an attempt the assigned-set sum would understate the exam's maximum, and an HR
report comparing ``official_score`` against ``max_score`` would read as a lower
percentage than the candidate actually achieved against the exam.

So the two numbers answer two different questions, on purpose:

* ``official_score`` — what this candidate earned, over the questions they were
  actually given. Only ``AttemptQuestionOrder`` can award points.
* ``max_score`` — what the exam is worth, over all of its questions.

A question the candidate was never assigned therefore contributes to the
denominator and never to the numerator, which is the only reading under which the
ratio means something.

Persistence and idempotency
---------------------------
``official_score`` and ``max_score`` are assigned together on the same
``AssessmentAttempt`` row and flushed once, so a partial write where one column
lands without the other is not reachable: both are in the caller's transaction
and commit or roll back as one unit. No separate score model, table, or column is
introduced.

The calculation is a pure function of persisted state, so recalculation is
idempotent: the same answers over the same assignment produce the same two
numbers, and a retry overwrites them with identical values. Overwriting is
deliberate. A "calculate once and refuse" guard would need a persisted
already-scored marker, which does not exist and would require a schema change;
recomputation needs no such marker and cannot disagree with itself.

``NULL`` means "not yet calculated" and is preserved as such: this service never
writes ``NULL`` over a value, and it never coerces a stored ``NULL`` to zero. A
calculated zero is written as ``Decimal("0.00")`` and is therefore
distinguishable from "not calculated".

Transaction ownership
---------------------
The caller owns the transaction: this service flushes but never commits and
never rolls back, matching every other service in this package. The attempt row is
locked ``SELECT ... FOR UPDATE`` before it is read or written, so two concurrent
calculations for one attempt serialize instead of interleaving.

SQLite ignores ``FOR UPDATE``. The SQLite tests prove the calculation, the
eligibility rules, and the idempotency of recomputation; they do not prove row
locking or real concurrent serialization, which would need the PostgreSQL suite
and are out of scope for this issue.

Privacy
-------
Nothing here reads or writes candidate answers beyond the selected option
identifier, question content, recording data, storage references, or invitation
tokens. The result carries no question text and no option text, so it cannot leak
the answer key.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption

__all__ = [
    "ELIGIBLE_STATUSES",
    "AttemptNotFoundError",
    "AttemptNotScorableError",
    "EmptyQuestionAssignmentError",
    "InconsistentQuestionSnapshotError",
    "OfficialScoreCalculationError",
    "OfficialScoreResult",
    "calculate_official_score",
]

#: The statuses FR-28 allows an official score for. ``Not Started``,
#: ``In Progress``, and ``Cancelled`` are the complement and are refused.
ELIGIBLE_STATUSES: tuple[AttemptStatus, ...] = (
    AttemptStatus.SUBMITTED,
    AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED,
)


class OfficialScoreCalculationError(Exception):
    """Base class for every failure this service raises as a domain error."""


class AttemptNotFoundError(OfficialScoreCalculationError):
    """No assessment attempt has the requested id."""


class AttemptNotScorableError(OfficialScoreCalculationError):
    """The attempt's status does not allow an official score.

    Raised for ``Not Started``, ``In Progress``, and ``Cancelled``. This is a
    lifecycle refusal: the attempt is not transitioned and no value is written.
    """


class InconsistentQuestionSnapshotError(OfficialScoreCalculationError):
    """An assigned question is not part of the attempt's own exam snapshot.

    The composite foreign keys normally bind every order row to the attempt's
    invitation and to that invitation's selected exam questions, so under a
    correctly migrated schema this cannot happen. It fails closed anyway:
    content that does not belong to the attempt's exam is not content this
    attempt may be scored against.
    """


class EmptyQuestionAssignmentError(OfficialScoreCalculationError):
    """The attempt has no assigned questions.

    An attempt with no ``AttemptQuestionOrder`` rows cannot be scored: there is no
    question it could have earned a weight from, so any official score would be a
    fabricated zero rather than a measured one. The exam-wide maximum is
    irrelevant here, because it describes the exam, not this attempt's assignment.

    The state is inconsistent or corrupt rather than a legitimate result, so the
    service fails closed instead of persisting a score that would be
    indistinguishable from a candidate who answered nothing.
    """


@dataclass(frozen=True)
class OfficialScoreResult:
    """The persisted outcome of one calculation.

    ``official_score`` and ``max_score`` are the values now held by the attempt
    row, and ``correct_question_count`` is how many assigned questions earned
    their weight. No question text, option text, or correctness flag is included,
    so the result cannot leak the answer key.
    """

    attempt_id: int
    status: AttemptStatus
    official_score: Decimal
    max_score: Decimal
    assigned_question_count: int
    correct_question_count: int


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refreshing any instance already in the session.

    The row lock serializes concurrent calculations for the same attempt. It is
    taken before the status is read, so the status that decides eligibility is
    the locked one and cannot change underneath the calculation.
    """

    attempt = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()

    if attempt is None:
        raise AttemptNotFoundError(f"Assessment attempt {attempt_id} does not exist")
    return attempt


def _assert_scorable(attempt: AssessmentAttempt) -> None:
    """Refuse an attempt whose status FR-28 does not allow a score for."""

    if attempt.status not in ELIGIBLE_STATUSES:
        raise AttemptNotScorableError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; "
            "an official score is only defined for Submitted, Timed Out, or "
            "Interrupted"
        )


def _read_assigned_questions(
    db: Session,
    attempt: AssessmentAttempt,
) -> list[tuple[int, int]]:
    """Return ``(exam_question_id, score)`` for the attempt's assigned questions.

    The assigned set comes from ``AttemptQuestionOrder``, which is the attempt's
    own persisted snapshot selection. The question bank is never read. Ordering
    by ``position`` keeps the read deterministic; the sum does not depend on it.
    """

    rows = db.execute(
        select(
            AttemptQuestionOrder.exam_question_id,
            ExamQuestion.score,
            ExamQuestion.exam_id,
        )
        .join(
            ExamQuestion,
            ExamQuestion.id == AttemptQuestionOrder.exam_question_id,
        )
        .where(AttemptQuestionOrder.attempt_id == attempt.id)
        .order_by(AttemptQuestionOrder.position.asc())
    ).all()

    if not rows:
        raise EmptyQuestionAssignmentError(
            f"Assessment attempt {attempt.id} has no assigned questions"
        )

    assigned: list[tuple[int, int]] = []
    for exam_question_id, score, exam_id in rows:
        if exam_id != attempt.exam_id:
            raise InconsistentQuestionSnapshotError(
                f"Exam question {exam_question_id} belongs to exam {exam_id}, "
                f"not to exam {attempt.exam_id} of attempt {attempt.id}"
            )
        assigned.append((exam_question_id, score))

    return assigned


def _read_selected_options(
    db: Session,
    attempt_id: int,
) -> dict[int, int | None]:
    """Return ``exam_question_id -> selected_option_id`` for the attempt.

    A question with no row here was never answered. A row whose value is ``None``
    was explicitly cleared. Both score zero, and they are kept distinct from each
    other only because the stored row exists.
    """

    rows = db.execute(
        select(
            CandidateAnswer.exam_question_id,
            CandidateAnswer.selected_option_id,
        ).where(CandidateAnswer.attempt_id == attempt_id)
    ).all()

    return {exam_question_id: selected_option_id for exam_question_id, selected_option_id in rows}


def _read_correct_options(
    db: Session,
    question_ids: list[int],
) -> dict[int, int]:
    """Return ``exam_question_id -> correct option id`` for the assigned questions.

    ``uq_exam_question_options_one_correct`` allows at most one correct option per
    question, so this mapping holds at most one identifier per question. A
    question with no correct option is simply absent, and a selection against it
    then earns nothing rather than raising: the scoring rule is "award the weight
    when the correct option was selected", and no correct option means it was not.
    """

    rows = db.execute(
        select(
            ExamQuestionOption.exam_question_id,
            ExamQuestionOption.id,
        )
        .where(ExamQuestionOption.exam_question_id.in_(question_ids))
        .where(ExamQuestionOption.is_correct.is_(True))
    ).all()

    return {exam_question_id: option_id for exam_question_id, option_id in rows}


def _read_exam_question_weights(
    db: Session,
    exam_id: int,
) -> list[int]:
    """Return the weight of every question belonging to the exam.

    This is the FR-28 maximum-score denominator: the exam's own questions, not the
    attempt's assigned subset. It reads ``ExamQuestion`` filtered by ``exam_id``,
    so the reusable question/template bank is never involved.

    The set is not required to be non-empty here. An attempt whose exam holds no
    questions at all is refused earlier by ``EmptyQuestionAssignmentError``, which
    fires on the assignment read; this read only supplies weights.
    """

    return list(
        db.scalars(
            select(ExamQuestion.score)
            .where(ExamQuestion.exam_id == exam_id)
            .order_by(ExamQuestion.id.asc())
        ).all()
    )


def calculate_official_score(db: Session, attempt_id: int) -> OfficialScoreResult:
    """Calculate and persist the official score of one attempt (FR-25, FR-28).

    Returns the values now held by the attempt row. Both columns are assigned and
    flushed together; nothing is committed or rolled back, because the caller owns
    the transaction.

    Raises:
        AttemptNotFoundError: No attempt has that id.
        AttemptNotScorableError: The status is ``Not Started``, ``In Progress``,
            or ``Cancelled``.
        EmptyQuestionAssignmentError: The attempt has no assigned questions.
        InconsistentQuestionSnapshotError: An assigned question belongs to a
            different exam than the attempt.
    """

    attempt = _lock_attempt(db, attempt_id)
    _assert_scorable(attempt)

    assigned = _read_assigned_questions(db, attempt)
    question_ids = [exam_question_id for exam_question_id, _ in assigned]

    selected_by_question = _read_selected_options(db, attempt.id)
    correct_by_question = _read_correct_options(db, question_ids)

    # FR-28's maximum is the exam's own total weight, independent of which
    # questions this attempt was assigned. It is summed separately so the two
    # numbers cannot be confused: ``official_score`` below is the only sum that
    # iterates the assigned set.
    max_score = Decimal(0)
    for weight in _read_exam_question_weights(db, attempt.exam_id):
        max_score += Decimal(weight)

    official_score = Decimal(0)
    correct_question_count = 0

    for exam_question_id, weight in assigned:
        selected_option_id = selected_by_question.get(exam_question_id)
        correct_option_id = correct_by_question.get(exam_question_id)

        # All three conditions are required. Without the two ``is not None``
        # guards, an unanswered question whose snapshot has no correct option
        # would compare ``None == None`` and award its weight.
        if (
            selected_option_id is not None
            and correct_option_id is not None
            and selected_option_id == correct_option_id
        ):
            official_score += Decimal(weight)
            correct_question_count += 1

    attempt.official_score = official_score
    attempt.max_score = max_score
    db.flush()

    return OfficialScoreResult(
        attempt_id=attempt.id,
        status=attempt.status,
        official_score=official_score,
        max_score=max_score,
        assigned_question_count=len(assigned),
        correct_question_count=correct_question_count,
    )
