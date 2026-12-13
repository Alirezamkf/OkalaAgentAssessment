"""Issue #133: candidate final-assessment-submission service (FR-22, FR-17).

Scope
-----
This service performs one candidate's final submission of their attempt. It
resolves the invitation, candidate, exam, and attempt from the validated
invitation token, moves the attempt from ``In Progress`` to ``Submitted``, stamps
the server instant on the existing ``assessment_attempts.completed_at`` column,
and reports how many snapshot questions were left unanswered.

After the authoritative ``Submitted`` transition, active webcam and screen
recording rows are finalized in the same caller-owned transaction. Existing
terminal source states and missing source rows are preserved by the dedicated
recording-finalization service.

It exposes no endpoint (Issue #134), computes no score (Issue #135), and does not
process a timeout (its own issue). It reads saved answer references to validate
their invitation-snapshot ownership and count unanswered questions, but never
changes answers or reads correctness data. It adds no column, no table, no
constraint, and no migration.

Authority
---------
* FR-22 (page 8): the candidate may submit from any question, after being told how
  many questions remain unanswered. Submission is therefore not gated on reaching
  the last question, and the unanswered count is reported with the confirmation.
* Section 6.2 (pages 5-6): the only route into ``Submitted`` is
  ``In Progress`` -> ``Submitted`` by the candidate's final submission.
* Section 5.3 (page 5): ``Submitted`` is terminal, so an answer can no longer be
  changed once this service has run.
* FR-17 (page 8): the server clock is authoritative for the attempt clock, so the
  submission instant is generated here and never accepted from the caller.
* NFR-04 (page 12): a server-confirmed answer survives, so this service reads
  answers and never writes, deletes, or recreates one.
* NFR-08 (page 13): logs carry no question text, no answer, no key, and no full
  invitation token.
* Acceptance criterion 9 (page 14): submission works from any question, and the
  questions left unanswered stay unanswered and score zero during the separate
  scoring process — which is why this service preserves them rather than filling
  or removing them.

Why the token, and never a caller-supplied identifier
----------------------------------------------------
The invitation token is the only credential. The candidate, exam, and attempt are
reached strictly through it, exactly as the identity, consent, start, auto-save,
and next-question services do. A caller cannot name an attempt, so it cannot
submit an attempt it does not hold the invitation for. The request body is
validated at the endpoint layer (Issue #134), where Issue #132's empty body with
``extra="forbid"`` refuses a smuggled ``attempt_id``, ``status``,
``submitted_at``, or ``official_score`` before this service is reached.

Why ``completed_at`` is the submission timestamp
------------------------------------------------
``assessment_attempts.completed_at`` already exists and already means "the server
instant this attempt ended". ``Submitted`` is one of the endings it covers, so
reusing it needs no schema change and no second source of truth. The Issue #132
response calls the value ``submitted_at`` at the API boundary; that is a rename,
not a column. No new field is introduced here.

Why the unanswered count comes from the whole snapshot
------------------------------------------------------
The count is taken over every ``AttemptQuestionOrder`` row belonging to the
attempt, not over the questions the candidate happened to reach. FR-22 and
acceptance criterion 9 both describe submission from *any* question with the
remaining questions left unanswered, so restricting the count to
``current_question_position`` or to already-presented questions would under-report
exactly the case the requirement is about.

A question is unanswered when it has no ``CandidateAnswer`` row at all, or when
its row exists with ``selected_option_id IS NULL``. The second case is a real and
distinct state: Issue #128 keeps the row on an explicit clear, so "answered and
then cleared" is stored as a ``NULL`` selection rather than a deleted row. Both
cases count as unanswered, which is also how Issue #135 reads them.

Why repeated submission is safe
-------------------------------
Submission is naturally idempotent: the attempt has one terminal state and one
completion instant. A second submission of an already-``Submitted`` attempt
returns the timestamp the first one recorded and writes nothing, so the original
instant survives and answers, question order, and status are untouched. That makes
a retried request, a double-clicked button, and two concurrent requests all
converge on the same outcome instead of the second one overwriting the first.

Concurrency
-----------
Lock order is **invitation -> attempt**, the order Issue #97 established and
Issue #128 follows. ``validate_invitation_token(..., for_update=True)`` locks the
invitation and refreshes the invitation, exam, and attempt from the database; the
attempt row is then locked with ``SELECT ... FOR UPDATE`` and
``populate_existing=True`` so the status this service decides on is the locked
row and not a stale identity-map copy. Two concurrent submissions for one attempt
therefore serialize, and the second one sees ``Submitted`` and takes the
idempotent path.

SQLite ignores ``FOR UPDATE``. The SQLite tests prove the persistence rules, the
eligibility gates, and the counting rule; the PostgreSQL test proves the row-lock
serialization.

Why an expired attempt is refused rather than submitted
-------------------------------------------------------
An ``In Progress`` attempt whose own deadline has passed is reported by the
validation service as ``EXPIRED``. This service refuses it and does not write
``Timed Out``: the timeout transition belongs to its own issue, and performing it
here would let a candidate's submission request silently rewrite an attempt's
ending. Refusing keeps the ending the server's decision.

Transaction ownership
---------------------
The caller owns the transaction: this service flushes the attempt and recording
changes but never commits, never rolls back, and never begins one. The submission
API commits them together and rolls them both back on any failure.

Privacy
-------
Nothing here logs the invitation token, question or option text, a selected
option, a correctness flag, an answer key, or a score. The log lines carry the
attempt identifier, the resulting status, and the unanswered count only.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import and_, exists, func, not_, or_, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.candidate_answer import CandidateAnswer
from app.models.exam_invitation import ExamInvitation
from app.models.exam_question import ExamQuestion
from app.models.exam_question_option import ExamQuestionOption
from app.schemas.candidate_assessment_submission import (
    CandidateAssessmentSubmissionResponse,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import validate_invitation_token
from app.services.recording_finalization import finalize_attempt_recordings

logger = logging.getLogger(__name__)

__all__ = [
    "AttemptExpiredError",
    "CandidateAssessmentSubmissionError",
    "InconsistentSubmissionStateError",
    "SubmissionNotAllowedError",
    "submit_candidate_assessment",
]


class CandidateAssessmentSubmissionError(Exception):
    """Base class for every failure this service raises as a domain error."""


class SubmissionNotAllowedError(CandidateAssessmentSubmissionError):
    """The invitation does not resolve to an attempt that may be submitted.

    Raised for an unusable token, for an invitation with no attempt, for a
    ``Not Started`` attempt, and for every terminal status other than
    ``Submitted``. The message for an unresolvable token is deliberately generic,
    so a refusal never reveals whether a candidate or an exam exists.
    """


class AttemptExpiredError(CandidateAssessmentSubmissionError):
    """The attempt's own deadline has passed while it is still ``In Progress``.

    Distinct from :class:`SubmissionNotAllowedError` because the outcome is not
    "never allowed" but "too late": the attempt has run out of time and its
    ``Timed Out`` transition belongs to the timeout issue. This service refuses
    and writes nothing, so a submission request cannot choose the ending.
    """


class InconsistentSubmissionStateError(CandidateAssessmentSubmissionError):
    """The stored rows contradict each other, so no safe answer exists.

    Raised when the attempt does not belong to the resolved invitation, an answer
    references a question or option outside that invitation's snapshot, or an
    attempt is already ``Submitted`` but carries no ``completed_at``. These are
    corrupt states rather than ordinary refusals.
    """


def _utc_now() -> datetime:
    """The server clock. The only source of time in this module."""

    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime.

    PostgreSQL preserves the offset. SQLite drops ``tzinfo`` on the way out, and
    this service always writes UTC, so a naive value read back from SQLite is
    attached to UTC rather than guessed at.
    """

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _resolve_attempt(
    db: Session,
    token: object,
    now_fn: Callable[[], datetime],
) -> tuple[AssessmentAttempt, ExamInvitation]:
    """Validate the token under a lock and return its attempt and invitation.

    The invitation lock is taken here, before the attempt lock, which is the
    approved order. ``for_update=True`` is required rather than optional because
    this caller makes a write decision from the outcome.

    Only two outcomes can lead to a submission decision: ``IN_PROGRESS`` and
    ``TERMINAL_ATTEMPT``. The second is admitted because an already-``Submitted``
    attempt must be answerable idempotently; every other terminal status is
    refused after the attempt is locked and its real status is read.
    """

    result = validate_invitation_token(db, token, now_fn=now_fn, for_update=True)

    if result.outcome is InvitationValidationOutcome.INVALID_TOKEN:
        raise SubmissionNotAllowedError(
            "The invitation does not resolve to a submittable assessment attempt"
        )

    if result.outcome is InvitationValidationOutcome.EXPIRED:
        raise AttemptExpiredError(
            "The assessment attempt is past its deadline and cannot be submitted"
        )

    if result.outcome not in (
        InvitationValidationOutcome.IN_PROGRESS,
        InvitationValidationOutcome.TERMINAL_ATTEMPT,
    ):
        # ELIGIBLE means no attempt or a Not Started one; NOT_YET_ACTIVE and
        # CANCELLED are invitation-level refusals. None of them is submittable.
        raise SubmissionNotAllowedError(
            "The invitation does not resolve to a submittable assessment attempt"
        )

    attempt = result.attempt
    invitation = result.invitation
    if attempt is None or invitation is None:
        # Defensive: both outcomes above are only produced for a resolved pair.
        raise SubmissionNotAllowedError(
            "The invitation does not resolve to a submittable assessment attempt"
        )

    return attempt, invitation


def _lock_attempt(db: Session, attempt_id: int) -> AssessmentAttempt:
    """Lock and return the attempt, refreshing any instance already in the session.

    The row lock serializes concurrent submissions for the same attempt. It is
    taken before the status is read, so what this service decides on is the locked
    row and cannot change underneath it.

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
        raise SubmissionNotAllowedError(
            "The invitation does not resolve to a submittable assessment attempt"
        )

    return attempt


def _assert_association(
    attempt: AssessmentAttempt,
    invitation: ExamInvitation,
) -> None:
    """Refuse an attempt that does not belong to the resolved invitation.

    The composite foreign key ``fk_attempt_invitation_identity`` already makes a
    mismatched triple unrepresentable, and the validation service refuses an
    incoherent resolution. This check is the cheap last line: if the rows ever
    disagree, submitting would stamp an ending onto an attempt the invitation does
    not own, so the service fails closed instead.
    """

    if (
        attempt.exam_invitation_id != invitation.id
        or attempt.candidate_id != invitation.candidate_id
        or attempt.exam_id != invitation.exam_id
    ):
        raise InconsistentSubmissionStateError(
            f"Assessment attempt {attempt.id} does not belong to its invitation"
        )


def _assert_answers_belong_to_snapshot(
    db: Session,
    attempt: AssessmentAttempt,
) -> None:
    """Reject stored answers outside this attempt's invitation snapshot."""

    assigned_question = exists(
        select(AttemptQuestionOrder.id)
        .join(
            ExamQuestion,
            ExamQuestion.id == AttemptQuestionOrder.exam_question_id,
        )
        .where(
            AttemptQuestionOrder.attempt_id == attempt.id,
            AttemptQuestionOrder.exam_invitation_id == attempt.exam_invitation_id,
            AttemptQuestionOrder.exam_question_id == CandidateAnswer.exam_question_id,
            ExamQuestion.exam_invitation_id == attempt.exam_invitation_id,
        )
    )
    selected_option_is_valid = exists(
        select(ExamQuestionOption.id).where(
            ExamQuestionOption.id == CandidateAnswer.selected_option_id,
            ExamQuestionOption.exam_question_id == CandidateAnswer.exam_question_id,
            ExamQuestionOption.exam_invitation_id == attempt.exam_invitation_id,
        )
    )
    invalid_answer = db.scalar(
        select(CandidateAnswer.id)
        .where(
            CandidateAnswer.attempt_id == attempt.id,
            or_(
                not_(assigned_question),
                and_(
                    CandidateAnswer.selected_option_id.is_not(None),
                    not_(selected_option_is_valid),
                ),
            ),
        )
        .limit(1)
    )
    if invalid_answer is not None:
        raise InconsistentSubmissionStateError(
            f"Assessment attempt {attempt.id} has an answer outside its invitation snapshot"
        )


def _count_unanswered(
    db: Session,
    attempt_id: int,
    invitation_id: int,
) -> int:
    """How many snapshot questions have no answer or a cleared answer.

    The count is taken over every ``AttemptQuestionOrder`` row for this attempt,
    so a question the candidate never reached counts exactly like one they
    skipped. A ``LEFT JOIN`` to the answer row covers both unanswered shapes in
    one pass: no row at all, and a row whose ``selected_option_id`` is ``NULL``.

    Nothing is filtered by ``current_question_position``: FR-22 makes submission
    possible from any question, so every remaining snapshot question is part of
    the number the candidate is told.
    """

    unanswered = (
        select(func.count())
        .select_from(AttemptQuestionOrder)
        .outerjoin(
            CandidateAnswer,
            and_(
                CandidateAnswer.attempt_id == AttemptQuestionOrder.attempt_id,
                CandidateAnswer.exam_question_id
                == AttemptQuestionOrder.exam_question_id,
            ),
        )
        .where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.exam_invitation_id == invitation_id,
            or_(
                CandidateAnswer.id.is_(None),
                CandidateAnswer.selected_option_id.is_(None),
            ),
        )
    )

    return db.execute(unanswered).scalar_one()


def submit_candidate_assessment(
    db: Session,
    token: object,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> CandidateAssessmentSubmissionResponse:
    """Submit the candidate's attempt, or confirm it was already submitted.

    The caller owns the transaction: this function flushes and returns, and never
    commits, rolls back, or begins one. The attempt and recording changes are
    committed together by the API route.

    Args:
        db: Caller-owned session.
        token: The raw invitation bearer token. It is the only credential, and no
            attempt identifier is accepted as an alternative.
        now_fn: Injectable server-side UTC clock for deterministic tests.

    Returns:
        The Issue #132 response: the ``Submitted`` status, the timezone-aware
        server instant the attempt was submitted at, and the number of snapshot
        questions left unanswered. No score, no key, no per-question detail.

    Raises:
        SubmissionNotAllowedError: The token is unusable, the invitation has no
            attempt, the attempt is ``Not Started``, or it is in a terminal status
            other than ``Submitted``.
        AttemptExpiredError: The attempt is ``In Progress`` but past its deadline.
        InconsistentSubmissionStateError: The attempt does not belong to the
            invitation, an answer is outside its snapshot, or it is ``Submitted``
            without a completion instant.
    """

    clock = now_fn or _utc_now

    # Step 1: the invitation, locked, then the attempt it resolves. Lock order is
    # invitation -> attempt.
    resolved, invitation = _resolve_attempt(db, token, clock)
    attempt = _lock_attempt(db, resolved.id)

    # Step 2: the locked attempt must belong to the invitation that resolved it.
    _assert_association(attempt, invitation)

    # Step 3: an already-submitted attempt is answered idempotently. The original
    # instant is reported and nothing is written, so a retry or a concurrent
    # duplicate cannot move the completion time.
    if attempt.status is AttemptStatus.SUBMITTED:
        if attempt.completed_at is None:
            raise InconsistentSubmissionStateError(
                f"Assessment attempt {attempt.id} is Submitted without a completion instant"
            )
        _assert_answers_belong_to_snapshot(db, attempt)
        unanswered = _count_unanswered(db, attempt.id, invitation.id)
        logger.info(
            "candidate_assessment_submission_repeated attempt_id=%s unanswered=%s",
            attempt.id,
            unanswered,
        )
        return CandidateAssessmentSubmissionResponse(
            status=AttemptStatus.SUBMITTED,
            submitted_at=_as_utc(attempt.completed_at),
            unanswered_question_count=unanswered,
        )

    # Step 4: every other status is refused. Only In Progress -> Submitted is a
    # candidate submission; Timed Out, Interrupted, and Cancelled are different
    # endings and must not be reported as a successful submission.
    if attempt.status is not AttemptStatus.IN_PROGRESS:
        raise SubmissionNotAllowedError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; "
            "only an In Progress attempt may be submitted"
        )

    # Step 5: count first, then transition. The count reads answers, which this
    # service never writes, so the order does not affect the result and the count
    # is taken against the state the candidate actually left behind.
    _assert_answers_belong_to_snapshot(db, attempt)
    unanswered = _count_unanswered(db, attempt.id, invitation.id)

    submitted_at = _as_utc(clock())
    attempt.status = AttemptStatus.SUBMITTED
    attempt.completed_at = submitted_at
    db.flush()
    # The attempt ending is authoritative. Finalize recordings in this same
    # caller-owned transaction so a recording-state error rolls submission back.
    finalize_attempt_recordings(db, attempt.id, now_fn=lambda: submitted_at)

    logger.info(
        "candidate_assessment_submitted attempt_id=%s status=%s unanswered=%s",
        attempt.id,
        attempt.status.value,
        unanswered,
    )

    return CandidateAssessmentSubmissionResponse(
        status=AttemptStatus.SUBMITTED,
        submitted_at=submitted_at,
        unanswered_question_count=unanswered,
    )
