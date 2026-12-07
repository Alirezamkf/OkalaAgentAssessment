"""Candidate final-assessment-submission contracts (Issue #132).

Scope
-----
This module defines the *shape* of the final-submission exchange and nothing
else. It performs no database access, no invitation lookup, no attempt lookup, no
status transition, no answer locking, and no scoring. Resolving the validated
invitation to the candidate's running attempt, refusing a submission from an
attempt that is not ``In Progress``, counting the questions the candidate left
unanswered, moving the attempt to ``Submitted``, and stamping
``assessment_attempts.completed_at`` all belong to the submission service and the
candidate-facing route (later issues). Issue #132 explicitly puts submission
business logic, attempt state transitions, answer locking, score calculation, and
the endpoint itself out of scope.

The requirement text behind this contract is FR-22 of the approved PRD (page 8),
supported by the attempt-status table in section 6.2 (page 5), the terminal-state
rule in section 5.3 (page 5), the error-behaviour table in section 9 (page 12),
and delivery item 9 (page 14). Where the issue wording and the PRD differ, the
PRD governs; the one place they diverge is recorded under
``unanswered_question_count`` below.

Why the request body is empty
-----------------------------
A final submission has nothing for the candidate to state. Everything the server
needs is already known: the invitation token identifies the invitation, and
through the invitation the Candidate, the exam, and the persisted attempt, exactly
as the identity, consent, start, answer-save, and next-question contracts
establish. The attempt is the one bound to that invitation, its status is the
server's own record, and the submission instant is the server clock's. A request
field for any of them would let a caller assert a fact the backend is supposed to
own.

The request type therefore declares no fields and inherits ``extra="forbid"``
from ``StrictModel``. That single setting is what refuses a smuggled
``attempt_id``, ``candidate_id``, ``exam_id``, ``exam_invitation_id``, ``token``,
``status``, ``submitted_at``, ``completed_at``, ``official_score``, ``max_score``,
``unanswered_question_count``, or ``hr_decision`` without naming any of them in
the contract. An empty body ``{}`` is the only accepted payload, and it is
accepted deliberately: the act of submitting is the request.

This type is the empty submission payload, not the whole request envelope. It
declares no token and no other credential field, and it must never gain one:
invitation validation and credential handling follow the existing candidate
invitation-validation contract and whatever credential convention the route that
serves this payload already follows. The merged candidate contracts carry the
invitation bearer token as a request-body field
(``CandidateAssessmentStartRequest``, ``CandidateConsentSubmissionRequest``,
``CandidateAnswerAutoSaveRequest``, and ``InvitationValidationRequest``), so a
route for this payload will most likely compose that token envelope around it
rather than add a field here. That composition is the route's decision and is not
asserted by this schema. No HTTP header and no transport-context credential is
claimed, because none exists in the current code. Keeping the credential out of
this type also keeps it out of any 422 echo for the payload itself, which is the
same reasoning the consent and start contracts document.

Why the response status is a single literal
-------------------------------------------
``status`` is typed ``Literal[AttemptStatus.SUBMITTED]`` rather than
``AttemptStatus``, following ``CandidateAssessmentStartResponse``, which pins its
own field to ``Literal[AttemptStatus.IN_PROGRESS]``. Section 6.2 (page 5) makes
``Submitted`` the state that means "the candidate performed the final
submission", and the transition table on page 6 admits exactly one route into it:
``In Progress`` -> ``Submitted`` by the candidate's final submission. A response
that could carry ``Timed Out``, ``Interrupted``, or ``Cancelled`` would describe a
different ending as a successful submission, and one that could carry
``In Progress`` would confirm a submission that did not happen. The literal makes
those outcomes unrepresentable rather than merely unlikely.

The literal admits both the enum member and its exact value string
(``"Submitted"``), because ``AttemptStatus`` is a ``str`` enum; it refuses every
other status, in either form.

Why ``submitted_at`` is the attempt's ``completed_at``
-----------------------------------------------------
``submitted_at`` is a response-contract name, not a database column. Its only
source is the existing server-generated ``assessment_attempts.completed_at``
value, written by the submission service when it moves the attempt to
``Submitted``. No column is added, no model is changed, and no migration is
implied: the field is a rename at the API boundary, so that a candidate-facing
contract speaks about a submission rather than about an internal completion
timestamp that also covers ``Timed Out`` and ``Interrupted`` endings.

The value must be timezone-aware, enforced here the same way the consent, start,
and answer-submission contracts enforce it. A naive timestamp would leave the
offset to be guessed by whoever reads it, and FR-17 (page 8) makes the server the
authority for the attempt clock, so the offset is part of the fact being reported.
The schema can check awareness; it cannot check that the value came from the
server clock, which is the service's obligation.

A bare number is refused rather than read as a Unix timestamp. Pydantic's
``datetime`` parser would otherwise accept ``0``, ``12345``, ``-1``, ``1.5``, and
``Decimal("12345")`` and silently turn each into an epoch-derived instant, which
is the opposite of a server-recorded submission time: the value would look
authoritative while meaning nothing the server ever wrote. The accepted forms are
therefore a timezone-aware ``datetime`` and an ISO 8601 string carrying an
explicit offset. A naive ``datetime``, an ISO string without an offset, a numeric
epoch in any numeric type, and an unparseable string are all refused.

Why ``unanswered_question_count`` is in the response
----------------------------------------------------
FR-22 (page 8) requires that, from any question, the candidate is told the number
of unanswered questions before the attempt is submitted, and delivery item 9
(page 14) repeats that the attempt is submitted from any question with the
remaining questions left unanswered. That announcement is a product requirement.

Where that count is carried is a separate decision. The PRD does not say the
submission confirmation is the field's home; carrying it in this response schema
is the explicitly approved product decision for Issue #132. It is a reasonable
home, because the confirmation is the last message the candidate receives and it
states what the server recorded, but it is a decision and not PRD wording.

The count is a count and nothing more. It never identifies which questions were
left unanswered, never carries their text, and never reveals whether an answered
question was answered correctly.

The type is a strict non-negative integer, matching the ``StrictNonNegativeInt``
convention already used for ``file_size_bytes``. ``StrictInt`` rather than
``int`` because a count is not a coercion target: ``True``, ``"3"``, and ``2.5``
are refused rather than silently turned into ``1``, ``3``, and ``2``. Zero is
valid and means the candidate answered everything, which is a real and expected
outcome, so the bound is ``ge=0`` and not ``gt=0``.

What is deliberately absent
---------------------------
Refused structurally by ``extra="forbid"`` on both types, and never to be added
without a PRD requirement:

* Attempt, candidate, exam, and invitation identifiers. The candidate addresses
  their own attempt through the invitation they already hold; echoing database
  identifiers back adds no capability and widens what a leaked response carries.
* Correct answers, the answer key, and any correct-option identifier. FR-03
  (page 6) keeps the key inside HR-authenticated server responses, and FR-13
  (page 7) forbids sending it to the candidate's browser at all.
* Correctness flags of any kind.
* ``official_score`` and ``max_score``. FR-03 and DD-19 keep the score from the
  candidate, including on their own result page; section 9 (page 12) repeats that
  the candidate page leaks neither key nor score in any state, and delivery item
  5 (page 14) states the candidate page has no score after final submission.
* ``hr_decision``, ``hr_decided_by_id``, ``hr_decision_updated_at``, and every
  other HR-only field. Section 6.3 (page 6) makes the decision HR's alone, and
  NFR-01 (page 12) restricts candidate answers and keys to an admin session.
* Per-question detail of any kind: question ids, text, images, options,
  positions, per-question scores, and the identities or content of the
  unanswered questions the count refers to.

The response says what the server recorded about the submission, not how the
assessment went.
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import Field, StrictInt, field_validator

from app.models.assessment_attempt import AttemptStatus
from app.schemas.base import StrictModel

__all__ = [
    "CandidateAssessmentSubmissionRequest",
    "CandidateAssessmentSubmissionResponse",
]

# A real non-negative integer, with no coercion. A boolean, a string, or a float
# could not stand in for a question count, and zero is a meaningful value.
StrictNonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class CandidateAssessmentSubmissionRequest(StrictModel):
    """A candidate's confirmation that the assessment is finished.

    The type declares no fields on purpose. The attempt is resolved from the
    validated invitation, its status is the server's record, and the submission
    instant comes from the server clock, so there is nothing left for the
    candidate to supply. An empty body is the whole request.

    Unknown fields are rejected, which is what refuses a smuggled ``attempt_id``,
    ``candidate_id``, ``token``, ``status``, ``submitted_at``, ``official_score``,
    ``max_score``, ``unanswered_question_count``, or ``hr_decision`` without
    naming any of them in the contract.
    """


class CandidateAssessmentSubmissionResponse(StrictModel):
    """Confirmation that an attempt was submitted, as the candidate sees it.

    Fields
    ------
    ``status``
        Always ``Submitted``. Typed as ``Literal[AttemptStatus.SUBMITTED]`` so no
        other ending is representable: section 6.2 (page 5) makes ``Submitted``
        the state reached by the candidate's final submission, and page 6 admits
        no other route into it. A response that could carry ``Timed Out``,
        ``Interrupted``, ``Cancelled``, or ``In Progress`` would misdescribe the
        outcome of the call.

    ``submitted_at``
        The server-recorded submission instant, sourced from the attempt's
        existing ``completed_at`` column. It must be timezone-aware. FR-17
        (page 8) makes the server the authority for the attempt clock, so the
        value never comes from the request.

    ``unanswered_question_count``
        How many questions the candidate left unanswered, as FR-22 (page 8)
        requires the candidate to be told before the attempt is submitted. It is
        a count only: never which questions, never their text, never whether an
        answered question was right. Zero means everything was answered.

    Deliberately absent: every identifier (attempt, candidate, exam, invitation),
    the answer key and any correct-option identifier, every correctness flag,
    ``official_score``, ``max_score``, ``hr_decision`` and all HR-only metadata,
    and any per-question detail. The response confirms the submission without
    disclosing the assessment result.
    """

    status: Literal[AttemptStatus.SUBMITTED]
    submitted_at: datetime
    unanswered_question_count: StrictNonNegativeInt

    @field_validator("submitted_at", mode="before")
    @classmethod
    def submitted_at_must_not_be_a_numeric_epoch(cls, value: object) -> object:
        """Refuse a bare number instead of reading it as a Unix timestamp.

        Pydantic's ``datetime`` parser accepts ``int``, ``float``, and
        ``Decimal`` values and converts each into an epoch-derived instant, so
        ``0`` would arrive as 1970-01-01 and ``12345`` as 03:25:45 that morning.
        Both are timezone-aware after conversion, which means the awareness check
        below would pass them. A submission instant is a value the server wrote,
        never a number a caller sent, so every numeric type is refused here
        before the parser can reinterpret it.

        ``bool`` is refused as well, even though Pydantic already rejects it: it
        is an ``int`` subclass, and naming it keeps the rule explicit rather than
        relying on the parser's own behaviour.

        This runs before the field's type check, so a ``datetime`` object, an ISO
        8601 string, and a rejected number are all still in their original form
        here.
        """

        if isinstance(value, bool) or isinstance(value, (int, float, Decimal)):
            raise ValueError(
                "submitted_at must be a timezone-aware datetime or an ISO 8601 "
                "string with an explicit offset; a numeric timestamp is not "
                "accepted"
            )
        return value

    @field_validator("submitted_at")
    @classmethod
    def submitted_at_must_be_timezone_aware(cls, value: datetime) -> datetime:
        """Reject naive timestamps so an offset is never guessed at the boundary."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("submitted_at must be timezone-aware")
        return value
