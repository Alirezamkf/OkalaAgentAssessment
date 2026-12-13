"""Issue #196 follow-up: candidate-scoped authorization for question images.

This module answers exactly one question: may the holder of this invitation
token read the bytes behind this image reference? It reads no image bytes. The
route retrieves them only after this service allows the request, so the
authorization decision and the storage read stay separate.

The resolution chain
--------------------
Every link is followed from the credential, never from the request:

``token`` -> ``ExamInvitation`` -> ``AssessmentAttempt`` -> ``AttemptQuestionOrder``
-> ``ExamQuestion`` (the invitation's own snapshot row) -> ``image_reference``

The image reference is compared against the candidate's *own* snapshot rows
only. A reference that belongs to another invitation, to another candidate, to a
template question, or to nothing at all is indistinguishable here: all of them
produce the same refusal. That is deliberate. The alternative, reporting "that
image exists but is not yours", would confirm another candidate's content to
whoever guessed a reference.

Why the attempt, and not just the invitation
--------------------------------------------
The PRD rule the storage service records (FR-02, FR-13, DD-32) is that a
candidate receives a question image only after that candidate's attempt has
validly entered ``In Progress``. So the attempt is a required link in the chain,
and its status is checked. A ``Not Started`` attempt has not begun, and every
terminal or interrupted status has ended delivery; neither may serve content.
The service never transitions an attempt to make a request valid.

Which outcomes permit an image
------------------------------
The lifecycle decision is ``validate_invitation_token``'s, which delegates to
``evaluate_invitation_eligibility`` -- the same function the token entry point
and the startup orchestration use, so this route cannot drift from the rest of
the candidate surface. Two outcomes permit an image:

* ``IN_PROGRESS``: a running attempt inside its own server deadline.
* ``TERMINAL_ATTEMPT``: the attempt already ran and ended.

The second is needed because the pre-submission review and the submitted result
stay readable after submission; refusing images there would show a candidate a
question with a broken image while the same question text still renders.
``TERMINAL_ATTEMPT`` is not a hole in FR-13. That rule governs *delivery of a
question during an assessment*; a finished attempt is no longer delivering, and
what the candidate is shown is their own already-seen snapshot. What the rule
forbids is serving an image from an attempt that never validly started, and
``TERMINAL_ATTEMPT`` is only reachable from an attempt that ran.

Why the outcome is not recomputed here
--------------------------------------
The outcome is taken from the validation that just ran, not re-derived. Two
reasons. Re-deriving would need a second clock, and two clocks can disagree, so
this module would be able to contradict the validation it depends on. And the
eligibility rules would then have a second implementation, which is exactly the
drift the shared function exists to prevent.

What *is* re-checked is the attempt row itself. The validation returns whatever
instance the session's identity map holds, and this route makes an authorization
decision from that attempt's status, so the row is re-read and the status is
required to still agree with the outcome. A status that changed between
validation and this read is refused rather than trusted.

Read-only
---------
No lock, no flush, no commit, no rollback, no ``begin()``. The caller owns the
transaction. Nothing here mutates an ORM entity, so a repeated request returns
the same decision.
"""

from dataclasses import dataclass

from sqlalchemy import and_, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.attempt_question_order import AttemptQuestionOrder
from app.models.exam_question import ExamQuestion
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.invitation_validation import (
    InvitationValidationResult,
    validate_invitation_token,
)

__all__ = [
    "CandidateQuestionImageAuthorizationError",
    "CandidateQuestionImageGrant",
    "authorize_candidate_question_image",
]

# The attempt statuses each permitted outcome must still agree with. The outcome
# is decided by the shared eligibility function; this map is only the
# consistency check between that decision and the re-read row.
_OUTCOME_STATUSES = {
    InvitationValidationOutcome.IN_PROGRESS: frozenset({AttemptStatus.IN_PROGRESS}),
    InvitationValidationOutcome.TERMINAL_ATTEMPT: frozenset(
        {
            AttemptStatus.SUBMITTED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.INTERRUPTED,
            AttemptStatus.CANCELLED,
        }
    ),
}


class CandidateQuestionImageAuthorizationError(Exception):
    """The caller may not read the requested image.

    One exception for every refusal reason, on purpose. The route maps it to a
    single fixed response, so a caller cannot learn from the answer whether the
    reference exists, belongs to someone else, or belongs to an attempt that is
    not running. The specific reason is kept off the wire entirely.
    """


@dataclass(frozen=True)
class CandidateQuestionImageGrant:
    """What the route needs after a successful authorization.

    ``image_reference`` is the stored reference, echoed from the matched snapshot
    row rather than from the request, so the route retrieves exactly the bytes
    the authorization decision was made about.
    """

    image_reference: str
    attempt_id: int
    exam_question_id: int


def _refuse() -> CandidateQuestionImageAuthorizationError:
    """A fresh refusal with a fixed, non-disclosing message."""

    return CandidateQuestionImageAuthorizationError(
        "question image is not available for this invitation"
    )


def _resolve_attempt(
    db: Session,
    validation: InvitationValidationResult,
) -> AssessmentAttempt:
    """The invitation's attempt, re-read, and required to agree with the outcome.

    The chain is verified before the row is trusted: the attempt must belong to
    the validated invitation, and to the validated candidate. A mismatch is a
    corrupt row rather than a candidate mistake, so it fails closed instead of
    deciding which record is authoritative -- the convention the surrounding
    candidate services already use.
    """

    attempt = validation.attempt
    invitation = validation.invitation
    candidate = validation.candidate
    if attempt is None or invitation is None or candidate is None:
        raise _refuse()

    if attempt.exam_invitation_id != invitation.id:
        raise _refuse()
    if attempt.candidate_id != candidate.id:
        raise _refuse()

    refreshed = db.scalars(
        select(AssessmentAttempt)
        .where(AssessmentAttempt.id == attempt.id)
        .execution_options(populate_existing=True)
    ).one_or_none()
    if refreshed is None:
        raise _refuse()

    # The status must still be one the outcome permits. ``Not Started`` is in no
    # permitted set, so an attempt that has not begun is refused here even if a
    # stale instance claimed otherwise.
    permitted = _OUTCOME_STATUSES.get(validation.outcome, frozenset())
    if refreshed.status not in permitted:
        raise _refuse()

    return refreshed


def _resolve_snapshot_question(
    db: Session,
    *,
    attempt_id: int,
    invitation_id: int,
    image_reference: str,
) -> ExamQuestion:
    """The candidate's own snapshot question carrying this image reference.

    The lookup is scoped four ways and every one of them is part of the query:

    * ``AttemptQuestionOrder`` binds the question to *this attempt*, so a
      question that exists in the invitation but is not part of this attempt's
      persisted order is not reachable.
    * the order row and the question must name the *same invitation*, joined on
      both key columns, so the composite relationship is honoured rather than
      approximated by the question id alone.
    * ``ExamQuestion.exam_invitation_id`` binds the row to *this invitation*, so
      another candidate's snapshot is not reachable even if a reference collides.
    * the reference itself must match.

    A question the attempt has not been served yet is therefore refused, which is
    the intended behaviour: the persisted order is what the attempt has been
    given, and an image for a question beyond it is content the candidate has not
    reached.
    """

    rows = db.scalars(
        select(ExamQuestion)
        .join(
            AttemptQuestionOrder,
            and_(
                AttemptQuestionOrder.exam_question_id == ExamQuestion.id,
                AttemptQuestionOrder.exam_invitation_id
                == ExamQuestion.exam_invitation_id,
            ),
        )
        .where(
            AttemptQuestionOrder.attempt_id == attempt_id,
            AttemptQuestionOrder.exam_invitation_id == invitation_id,
            ExamQuestion.exam_invitation_id == invitation_id,
            ExamQuestion.image_reference == image_reference,
        )
    ).all()

    if len(rows) != 1:
        # Zero rows is "not yours, or not served to you". More than one row means
        # one reference is attached to two questions of this invitation, which the
        # schema permits; refusing is the fail-closed answer rather than picking
        # one arbitrarily.
        raise _refuse()

    return rows[0]


def authorize_candidate_question_image(
    db: Session,
    token: object,
    image_reference: object,
) -> CandidateQuestionImageGrant:
    """Authorize one candidate image request, or refuse it.

    Args:
        db: Caller-owned session. Read-only here.
        token: The raw invitation bearer token. It is the only credential.
        image_reference: The reference from the request path. It is treated as
            untrusted input and is only ever compared against the candidate's own
            snapshot rows.

    Returns:
        A grant naming the matched snapshot row and the stored reference.

    Raises:
        CandidateQuestionImageAuthorizationError: For every refusal. The route
            maps it to one fixed response, so the reason never reaches the
            client.
    """

    if not isinstance(image_reference, str) or not image_reference.strip():
        raise _refuse()

    validation = validate_invitation_token(db, token)
    if validation.outcome not in _OUTCOME_STATUSES:
        # Refused before any snapshot read: an invalid, expired, cancelled,
        # not-yet-active, or not-started invitation has no image to serve.
        raise _refuse()

    attempt = _resolve_attempt(db, validation)

    question = _resolve_snapshot_question(
        db,
        attempt_id=attempt.id,
        invitation_id=validation.invitation.id,
        image_reference=image_reference,
    )

    return CandidateQuestionImageGrant(
        image_reference=question.image_reference,
        attempt_id=attempt.id,
        exam_question_id=question.id,
    )
