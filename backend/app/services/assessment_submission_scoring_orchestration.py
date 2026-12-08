"""Issue #136: assessment submission and scoring orchestration (FR-25, FR-28).

Scope
-----
This module sequences two services that already exist and own all of their own
rules. It does not decide whether an attempt may be submitted, does not compute a
score, does not transition a status, does not read an answer key, does not expose
an endpoint, and does not build a candidate-facing payload. Its whole job is to
make one submission durable and then, separately, make the official score
durable, in that order and with the boundary between them made explicit.

The two collaborators are:

* :func:`app.services.candidate_assessment_submission.submit_candidate_assessment`
  (Issue #133) -- the authoritative submission. Token validation under lock,
  attempt resolution through the invitation, the ``In Progress`` -> ``Submitted``
  transition, the server completion instant, the unanswered count, and the
  idempotent repeat all stay there.
* :func:`app.services.official_score_calculation.calculate_official_score`
  (Issue #135) -- the official score. Eligibility, the assigned-question
  snapshot, the exam-wide maximum, the arithmetic, and the idempotent
  recalculation all stay there.

Neither rule set is copied, re-derived, or re-ordered here. If a rule needs to
change, it changes in the service that owns it.

Why the attempt is resolved from the token, and never from the caller
---------------------------------------------------------------------
The candidate-facing submission response (Issue #132) deliberately carries no
attempt identifier, and this module does not add one: widening that contract
would widen what a leaked response contains, and the candidate never needs an id
because they address their own attempt through the invitation they already hold.

Scoring needs an attempt id, though, so it is resolved from the same credential
that drove the submission. After the submission commits, the invitation's attempt
is ``Submitted``, which
:func:`app.services.invitation_validation.validate_invitation_token` reports as
``TERMINAL_ATTEMPT`` **with the attempt resolved**. That is the resolution path
used here, and it is the same one a retry takes, so a first request and a retry
cannot disagree about which attempt they are scoring.

The resolution is a read, so it takes no row lock (``for_update=False``). The
write decision was already made by the submission service under its own lock; a
lock here would only serialize a reader against a writer for no benefit.

Transaction design, and why a scoring failure cannot undo the submission
-----------------------------------------------------------------------
This is the one place in the package that owns a transaction, and it does so
because the requirement cannot be met any other way. Every other service here
flushes and leaves the commit to its caller, which is exactly right when the
caller has one unit of work. This module has **two** units of work that must not
share a fate, so it commits between them:

1. **Submission unit.** ``submit_candidate_assessment`` runs, then this module
   commits. If that commit fails, the session is rolled back and the failure is
   raised: nothing was submitted, and the candidate may retry.
2. **Scoring unit.** The attempt is resolved, ``calculate_official_score`` runs,
   then this module commits again. If scoring or its commit fails, the session is
   rolled back and a scoring failure is raised.

The ordering is what makes the guarantee real rather than hopeful. Once step 1
has committed, the ``Submitted`` status and the completion instant are durable
rows in the database. Step 2's rollback can only discard work staged after that
commit, which is the score assignment and nothing else. There is no code path in
which a scoring rollback reaches back and un-commits step 1, because the database
has already accepted it. A scoring failure therefore leaves the attempt
``Submitted`` with the original completion instant, and ``official_score`` /
``max_score`` still ``NULL`` -- which is precisely the state a retry needs.

The alternative -- one transaction for both -- would be actively wrong. A scoring
error would roll back the submission with it, so a candidate whose answers were
accepted would be returned to ``In Progress`` by a failure in a calculation they
cannot influence. That is the outcome the issue forbids, and it is unreachable
here by construction rather than by a compensating write.

Nothing is written to mark "submitted but not yet scored". Issue #135's
calculation is a pure function of persisted state and is idempotent, and ``NULL``
already means "not calculated", so a retry needs no marker and no new column. The
absence of a marker is the design, not an omission.

Retries
-------
A retry is the same call again, and both halves are idempotent for their own
reasons:

* the submission service answers an already-``Submitted`` attempt from its own
  record, returning the **original** ``completed_at`` rather than moving it, so a
  retry cannot rewrite when the candidate finished;
* the calculation recomputes the same two numbers from the same answers and the
  same snapshot, so re-running it after a failure overwrites ``NULL`` with the
  correct values and re-running it after a success writes identical values.

A retry is therefore safe whether the previous attempt failed during scoring or
succeeded entirely, and it needs no knowledge of which happened.

Concurrency
-----------
Two concurrent orchestration calls for one attempt do not double-submit: the
submission service locks the invitation and the attempt, and the loser reads
``Submitted`` and takes the idempotent path with the winner's timestamp. Both
then score. ``calculate_official_score`` locks the attempt row ``FOR UPDATE`` and
computes from persisted state, so on PostgreSQL the two calculations serialize
and write the same values; on SQLite ``FOR UPDATE`` is a no-op and the tests
prove the repeated-call behaviour rather than real serialization. No read-modify-
write on a score is performed here, so there is nothing for two writers to
interleave incorrectly.

Error handling
--------------
Submission refusals propagate unchanged as Issue #133's domain errors: this module
does not translate them, because the caller decides what a refusal means. A
scoring failure is wrapped in :class:`ScoreCalculationFailedError`, which states
the one thing the caller must know -- the submission is already durable -- and
carries a generic message, with the underlying cause attached for the server log
rather than for a client. Unexpected programming errors are never caught: only
the two services' domain errors and ``SQLAlchemyError`` are handled, so a genuine
bug surfaces as itself instead of being reported as a scoring failure.

Privacy
-------
Two separate surfaces, with different rules.

**The candidate-facing response** is Issue #132's, and this module does not touch
it. It carries no official score, no maximum score, no attempt or other
identifier, no correct answers, and no scoring internals (FR-03, FR-13, DD-19).
Nothing here adds a field to it, and no endpoint is added or modified.

**The internal result** carries the submission facts Issue #132 publishes plus the
two score columns, because a backend caller that orchestrates submission and
scoring needs the persisted values. It is not a response body and is not exposed
through any candidate API. Even so it carries no attempt, candidate, exam, or
invitation identifier, no question or option text, no correct-option identifier,
and no per-question correctness, so mishandling it cannot disclose the answer key.

**Logs** carry status only. No raw token, no token hash, no attempt or other
identifier, no question content, no answer data, and no score value is logged on
any path, success or failure. A failure logs the error type, which names the
failure without describing the assessment.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AttemptStatus
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.candidate_assessment_submission import (
    CandidateAssessmentSubmissionError,
    submit_candidate_assessment,
)
from app.services.invitation_validation import validate_invitation_token
from app.services.official_score_calculation import (
    OfficialScoreCalculationError,
    calculate_official_score,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AttemptResolutionError",
    "ScoreCalculationFailedError",
    "SubmissionScoringOrchestrationError",
    "SubmissionScoringResult",
    "submit_and_score_assessment",
]


class SubmissionScoringOrchestrationError(Exception):
    """Base class for every failure this module raises as its own error."""


class AttemptResolutionError(SubmissionScoringOrchestrationError):
    """The submitted attempt could not be resolved from the invitation token.

    Raised only after a submission has already committed, when the token no
    longer resolves to a ``Submitted`` attempt. That is a contradiction rather
    than a candidate-facing refusal: the submission service just reported success
    for this credential, so the row it wrote must be reachable through it. The
    submission stays durable; only scoring is skipped.
    """


class ScoreCalculationFailedError(SubmissionScoringOrchestrationError):
    """Scoring failed after the submission was already committed.

    The message is deliberately generic. The submission is durable, the score
    columns are untouched, and the caller's correct response is to retry or to
    report a server-side failure -- none of which needs the scoring internals.
    The underlying cause is attached for the server log, not for a client.
    """


@dataclass(frozen=True)
class SubmissionScoringResult:
    """The internal outcome of one orchestration, for a backend caller.

    This is not a candidate-facing response and must not be treated as one. It is
    not returned by any endpoint, not serialized into a candidate payload, and not
    part of any API contract. Issue #132 owns the candidate-facing submission
    response, and that response carries no score, no maximum, no identifiers, and
    no scoring internals; nothing here changes it. The two score fields exist
    because a backend caller that orchestrates submission and scoring legitimately
    needs the persisted values, and dropping them would only force that caller to
    re-read the row it just wrote.

    ``status``, ``submitted_at``, and ``unanswered_question_count`` mirror the
    submission facts Issue #132 publishes, carried through unchanged.
    ``submitted_at`` is the attempt's own completion instant, so a repeated
    request reports the original value rather than the time of the repeat.

    ``official_score`` and ``max_score`` are the values now held by the attempt
    row. A calculated zero is ``Decimal("0.00")`` and is therefore distinguishable
    from a ``NULL`` that has not been calculated; this module never invents a
    zero to stand in for a missing score.

    Deliberately absent: every identifier (attempt, candidate, exam, invitation),
    question and option text, the correct-option identifier, per-question
    correctness, and the count of correct questions. Even as an internal value the
    result carries nothing that would disclose the answer key if it were ever
    mishandled.
    """

    status: AttemptStatus
    submitted_at: datetime
    unanswered_question_count: int
    official_score: Decimal
    max_score: Decimal


def _utc_now() -> datetime:
    """The server clock, used only when the caller injects none."""

    return datetime.now(timezone.utc)


def _is_score_calculation_error(exc: BaseException) -> bool:
    """Whether ``exc`` is one of Issue #135's domain errors.

    Kept as a helper rather than a second ``except`` clause so the intent is
    explicit: only the scoring service's own error family is reclassified as a
    scoring failure, and everything else keeps propagating as itself.
    """

    return isinstance(exc, OfficialScoreCalculationError)


def _resolve_submitted_attempt(db: Session, token: object, now_fn: Callable[[], datetime]):
    """Resolve the attempt this token already submitted, or fail closed.

    The token is the only credential, exactly as in every other candidate service.
    ``TERMINAL_ATTEMPT`` is the outcome the validation service reports for an
    attempt in any terminal status, and it is the only outcome that both names an
    attempt and is reachable here: the submission service has just confirmed a
    ``Submitted`` row for this credential.

    The resolved attempt's status is checked rather than assumed. A terminal
    attempt that is ``Timed Out``, ``Interrupted``, or ``Cancelled`` is not the
    attempt this call submitted, and scoring it would attribute a score to a
    different ending. Failing closed keeps the two apart.

    The read takes no row lock. The write decision was made under the submission
    service's own locks; this is a lookup, and a lock here would serialize a reader
    against a writer without protecting anything.
    """

    result = validate_invitation_token(db, token, now_fn=now_fn, for_update=False)

    if result.outcome is not InvitationValidationOutcome.TERMINAL_ATTEMPT:
        raise AttemptResolutionError(
            "The invitation does not resolve to a terminal assessment attempt "
            "after submission"
        )

    attempt = result.attempt
    if attempt is None:
        # Defensive: TERMINAL_ATTEMPT is only produced for a resolved attempt.
        raise AttemptResolutionError(
            "The invitation does not resolve to a terminal assessment attempt "
            "after submission"
        )

    if attempt.status is not AttemptStatus.SUBMITTED:
        raise AttemptResolutionError(
            f"Assessment attempt {attempt.id} is {attempt.status.value}; only a "
            "Submitted attempt may be scored by this orchestration"
        )

    return attempt


def submit_and_score_assessment(
    db: Session,
    token: object,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> SubmissionScoringResult:
    """Submit the candidate's attempt, then persist its official score.

    This is a backend orchestration entry point, not a candidate-facing one. Its
    result is an internal value for a backend caller that needs the persisted
    score; it is not a response body, it is not serialized to a candidate, and no
    candidate API exposes it. The candidate-facing contract stays Issue #132's
    response, which carries no score, no maximum, no identifiers, and no scoring
    internals -- see the module docstring.

    The caller owns the session but not the two commits inside it: this function
    commits the submission before it scores, which is the boundary that makes a
    scoring failure unable to undo a successful submission. See the module
    docstring for why that boundary is required and why it is safe.

    Args:
        db: Caller-owned session. This function commits twice and rolls back on
            failure; it never leaves an open transaction behind.
        token: The raw invitation bearer token. It is the only credential, and no
            attempt identifier is accepted as an alternative.
        now_fn: Injectable server-side UTC clock, forwarded to both collaborators
            so a test can pin the submission instant and the deadline comparison.

    Returns:
        An internal :class:`SubmissionScoringResult` for backend processing: the
        submission facts plus the two persisted score columns. It carries no
        identifier, answer key, or scoring internal, and it is not a
        candidate-facing response.

    Raises:
        SubmissionNotAllowedError: The attempt may not be submitted (Issue #133).
            The session is rolled back and the exception is re-raised unchanged.
        AttemptExpiredError: The attempt ran out of time (Issue #133). The session
            is rolled back and the exception is re-raised unchanged.
        InconsistentSubmissionStateError: The stored rows contradict each other
            (Issue #133). The session is rolled back and the exception is
            re-raised unchanged.
        SQLAlchemyError: The submission or its commit failed. Nothing was
            submitted, the session is rolled back, and scoring never starts.
        AttemptResolutionError: The submitted attempt could not be resolved from
            the token. The submission, if it happened, stays durable.
        ScoreCalculationFailedError: Scoring or its commit failed. The submission
            stays durable and the score columns are untouched.
    """

    # Step 1: the authoritative submission, in its own unit of work.
    #
    # The service call and its commit share one boundary on purpose. The service
    # flushes and does not commit, so a failure can surface either from the
    # service's own flush or from the commit that follows it; both mean the
    # submission did not land, and both must leave the caller's session clean.
    # Splitting them would let a failure escape with a dirty session and no
    # rollback.
    #
    # Two failure families reach this boundary and both are rolled back:
    #
    # * ``SQLAlchemyError`` -- a persistence failure.
    # * ``CandidateAssessmentSubmissionError`` -- Issue #133's domain refusals
    #   (``SubmissionNotAllowedError``, ``AttemptExpiredError``,
    #   ``InconsistentSubmissionStateError``). These are not persistence failures,
    #   but the service reads before it refuses, so the session is left holding an
    #   open read transaction. Rolling back releases it; without that the caller
    #   inherits a session that is still in a transaction it never started.
    #
    # Neither family is translated. Both are re-raised as the exact object that was
    # raised, because this module has nothing to add to them: a refusal is a
    # refusal, not a scoring failure, and nothing was submitted. Scoring is never
    # reached, because the exception leaves the function.
    try:
        submission = submit_candidate_assessment(db, token, now_fn=now_fn)
        db.commit()
    except (SQLAlchemyError, CandidateAssessmentSubmissionError):
        db.rollback()
        raise

    # Status only. The unanswered count is derived from the candidate's answers and
    # is not logged here, and no score value is logged anywhere in this module.
    logger.info(
        "assessment_submission_committed_before_scoring status=%s",
        submission.status,
    )

    # Step 2: scoring, in a second unit of work. The submission above is already
    # durable, so a rollback here discards the score assignment only.
    try:
        attempt = _resolve_submitted_attempt(db, token, now_fn or _utc_now)
        score = calculate_official_score(db, attempt.id)
        db.commit()
    except SQLAlchemyError as exc:
        # A persistence failure during resolution, scoring, or the score commit.
        # The submission is already committed and is not affected by this
        # rollback; the score columns keep whatever they held, which is NULL on a
        # first attempt and the previous values on a retry.
        db.rollback()
        logger.warning(
            "assessment_scoring_persist_failed submission_durable=true error=%s",
            type(exc).__name__,
        )
        raise ScoreCalculationFailedError(
            "The assessment was submitted but its official score could not be "
            "calculated"
        ) from exc
    except SubmissionScoringOrchestrationError:
        # The attempt could not be resolved. Nothing was staged, but the session
        # is rolled back anyway so the caller receives a clean one, and the
        # submission stays durable.
        db.rollback()
        raise
    except Exception as exc:
        # A domain refusal from Issue #135 (an ineligible status, an empty
        # assignment, an inconsistent snapshot) is a scoring failure from this
        # module's point of view: the submission is durable and the score is not.
        #
        # This handler is deliberately narrow in what it treats as a scoring
        # failure. Only Issue #135's own base class is caught, so an unexpected
        # programming error is not relabelled as a scoring problem.
        if not _is_score_calculation_error(exc):
            db.rollback()
            raise
        db.rollback()
        logger.warning(
            "assessment_scoring_domain_refused submission_durable=true error=%s",
            type(exc).__name__,
        )
        raise ScoreCalculationFailedError(
            "The assessment was submitted but its official score could not be "
            "calculated"
        ) from exc

    # Status only. The two score values are deliberately not logged: they are the
    # assessment outcome, and an operator reading logs has no need for them.
    logger.info(
        "assessment_scored_after_submission status=%s",
        score.status,
    )

    return SubmissionScoringResult(
        status=submission.status,
        submitted_at=submission.submitted_at,
        unanswered_question_count=submission.unanswered_question_count,
        official_score=score.official_score,
        max_score=score.max_score,
    )
