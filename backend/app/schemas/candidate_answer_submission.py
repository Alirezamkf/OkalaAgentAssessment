"""Candidate answer-submission contracts (Issue #127).

Scope
-----
This module defines the *shape* of the answer-submission exchange and nothing
else. It performs no database access, no invitation lookup, no option-membership
check, no current-question check, and no persistence. Resolving the validated
invitation and the persisted attempt state, confirming the option belongs to the
candidate's assigned snapshot, confirming the question is the attempt's current
question, refusing changes after a terminal status, and writing the
``CandidateAnswer`` row all belong to the answer service (a later issue).

The approved PRD PDF is not present in this repository, so the requirement text
of FR-05, FR-06, FR-17, FR-19, and FR-22 could not be read verbatim. This
contract follows Issue #127's explicit scope (snapshot-option identifier or an
explicit clear; no bank identifiers; no candidate-supplied attempt or question
identifiers; nullable selection semantics; no correctness, score, or HR fields)
and the conventions the already-merged candidate contracts establish. Where the
PRD might demand more, this module does not invent it.

Why the request carries no attempt or question identifier
---------------------------------------------------------
Issue #127 forbids accepting arbitrary candidate-supplied attempt or question
identifiers "when these are resolvable from the validated invitation and
persisted attempt state", and they are: the invitation token identifies the
invitation, and through the invitation the Candidate and the target exam, exactly
as in the identity, consent, and start contracts. The attempt is found from the
persisted attempt state, and the question is the attempt's own persisted current
question (Issue #126 made ``current_question_position`` authoritative). A request
that carried an ``attempt_id`` or ``exam_question_id`` would let the caller aim a
saved answer at an attempt or question it chose, which is precisely the target
manipulation the issue refuses. A smuggled identifier is rejected by
``extra="forbid"`` without being named in the contract.

The invitation token itself arrives through the transport credential context the
start contract established, not as a second body field: this exchange addresses
an attempt the candidate has already started, so the request body carries the
selection and nothing else. The service layer binds the credential to the
attempt it resolves.

Why the snapshot option identifier, and why it is strict
--------------------------------------------------------
The candidate saw the options of *their exam snapshot* (the ``ExamQuestionOption``
rows of the exam's persisted question set), and their selection is stored as a
snapshot option (``CandidateAnswer.selected_option_id`` references
``exam_question_options.id``). The question bank's ``QuestionOption`` rows are a
different table with different identifiers. Accepting a bank identifier as an
authoritative target would let a selection mean something the persistence layer
cannot represent; the composite foreign key
``fk_candidate_answers_selected_option_exam_question`` deliberately refuses a
cross-table mix. The field is therefore the snapshot option's own positive
integer, with no coercion: ``StrictInt`` rather than ``PositiveInt``, because
``PositiveInt`` would accept ``True`` (as ``1``) and ``"17"`` (as ``17``), and a
database identifier is not a coercion target.

Why clearing is explicit, and not an omitted or null field
----------------------------------------------------------
``CandidateAnswer.selected_option_id`` is nullable, and a cleared answer is a
deliberate candidate action: they removed the selection they had made. The
contract distinguishes three shapes and keeps them apart:

* ``{"selected_option_id": 17}`` — select.
* ``{"clear": true}`` — explicitly clear. ``clear`` must be a real boolean
  ``True``; ``"true"``, ``1``, and truthy stand-ins are refused, exactly as the
  consent contract refuses them for ``accepted``.
* ``{}`` — malformed. The request type requires *either* a selection *or* a
  clear, never neither, and never both. An empty body is not a silent clear:
  clearing is an act the candidate performs, so it must be stated.

Why an explicit null is refused
-------------------------------
``selected_option_id: null`` alongside ``clear: true``, or as a stand-in for a
clear, is not representable: a field the client wrote as ``null`` is refused,
because writing null is not selecting an option and not clearing either. A
before-validator on the field sees the client's raw input before any default is
applied, so an omitted field (which never arrives at the validator) and an
explicitly supplied null (which does) are told apart reliably. This closes the
gap where ``{"selected_option_id": null, "clear": true}`` parsed as a valid
clear: the body would have carried a field the client chose to write, and a
clear request carries ``clear`` and nothing else.

A model-level cross-field rule over the whole body would echo that body in a
FastAPI 422 response, the same reasoning the consent and start contracts
document for their token handling. The shape is therefore enforced structurally
by the field validators and the exclusivity validator, so no validator ever
echoes the input.

Why the response confirms without revealing
-------------------------------------------
The response states what the server now holds for the question: the stored
selection (the snapshot option identifier, or null after a clear) and the
server-recorded submission instant. ``submitted_at`` comes from the server clock
and must be timezone-aware, the same rule the start contract enforces.

Deliberately absent, and refused by ``extra="forbid"``: ``is_correct``,
``correct``, ``score``, ``correct_option_id``, ``answer``, ``exam_question_id``,
``attempt_id``, ``question_id``, ``token``, ``candidate_id``, and every HR-only
field. A candidate-facing contract cannot carry a correctness flag or a score at
all: FR-03/FR-13 keep the answer key away from the candidate's browser, and a
response field that could carry one would be an answer-key leak waiting for a
caller. Authorization, option membership, the current-question check, and the
terminal-state refusal (FR-22) are service-layer decisions this schema neither
makes nor previews.
"""

from datetime import datetime
from typing import Annotated

from pydantic import (
    Field,
    StrictInt,
    field_validator,
    model_validator,
)

from app.schemas.base import StrictModel

# A real positive integer, with no coercion. A boolean or a string could not
# stand in for the snapshot option identifier.
StrictPositiveInt = Annotated[StrictInt, Field(gt=0)]


class CandidateAnswerSubmissionRequest(StrictModel):
    """A candidate's selection, or explicit clear, for the current question.

    Fields
    ------
    ``selected_option_id``
        The snapshot ``ExamQuestionOption`` identifier the candidate selected.
        It is the snapshot option's own id, never a question-bank identifier.
        Present only in a selection request, and never as an explicit null.

    ``clear``
        The explicit clear operation, and the only value it can hold is ``True``.
        A cleared request carries ``clear: true`` and nothing else.

    Exactly one of the two must be present. Unknown fields are rejected, which
    is what refuses a smuggled ``attempt_id``, ``exam_question_id``,
    ``question_id``, ``is_correct``, ``score``, or ``token`` without naming any
    of them in the contract.
    """

    selected_option_id: StrictPositiveInt | None = Field(
        default=None,
        description=(
            "Selected snapshot option id. Omitted when clearing; an explicit "
            "null is never a selection."
        ),
    )
    clear: bool = Field(
        default=False,
        description="Explicitly clear the selection. Must be the boolean true.",
    )

    @field_validator("selected_option_id", mode="before")
    @classmethod
    def explicit_null_is_not_a_selection(cls, value: object) -> object:
        """Refuse ``selected_option_id: null`` when the client supplied it.

        Pydantic maps an omitted field to the default and an explicitly
        supplied ``null`` to ``None``, and the parsed value cannot tell the two
        apart on its own. This validator runs before the field's type check, so
        it sees the client's raw input: a null arriving there is a null the
        client wrote, not the model's default filling in for an omission. A
        written null is not a selection, so it is refused rather than silently
        defaulted, which also refuses ``{"selected_option_id": null, "clear":
        true}``: the clear body carries ``clear`` and nothing else.

        An omitted field never reaches this validator with a value the client
        wrote, so the default path is untouched.
        """

        if value is None:
            raise ValueError(
                "selected_option_id must be omitted or a positive integer; "
                "a null is not a selection"
            )
        return value

    @model_validator(mode="after")
    def exactly_one_operation(self) -> "CandidateAnswerSubmissionRequest":
        """Require a selection XOR an explicit clear; refuse both and neither.

        An empty body is malformed, not a silent clear: clearing is a deliberate
        act the candidate performs, so it must be stated. Selecting while asking
        to clear is a contradiction, and is refused rather than resolved.

        ``clear`` is validated by the before-validator, which admits only a real
        boolean ``True`` (or the default ``False``), then checked here together
        with the selection. ``"true"``, ``1``, and truthy stand-ins never reach
        the XOR check, exactly as the consent contract refuses them for
        ``accepted``.
        """

        selected = self.selected_option_id is not None
        clearing = self.clear is True

        if selected and clearing:
            raise ValueError(
                "A request cannot both select an option and clear the selection"
            )
        if not selected and not clearing:
            raise ValueError(
                "A request must either select an option or explicitly clear it"
            )
        return self

    @field_validator("clear", mode="before")
    @classmethod
    def clear_must_be_a_real_boolean(cls, value: object) -> object:
        """Admit only an explicitly supplied boolean ``True``.

        The clear operation is an affirmative act, so the only acceptable value
        a client can write is ``True``. An explicitly supplied ``False`` states
        no operation and is refused, not defaulted: a body that writes ``false``
        chose to say something, and what it said is invalid. Strings, numbers,
        and ``None`` are refused for the same reason.

        An omitted ``clear`` never reaches a validator, so the ``False`` default
        that a selection request carries is untouched here.
        """

        if value is True:
            return True
        raise ValueError("clear must be submitted as the boolean true")


class CandidateAnswerSubmissionResponse(StrictModel):
    """Confirmation of the stored answer state for the current question.

    Fields
    ------
    ``selected_option_id``
        The snapshot option id now stored for the question, or ``null`` after a
        clear. It echoes the persisted selection, never a client-supplied
        target, and never the correctness of any option.

    ``submitted_at``
        The server-recorded submission instant, from the server clock. It must
        be timezone-aware: a naive timestamp would leave the offset to be
        guessed by whoever reads it.

    Deliberately absent: every correctness flag, the correct answer, any score,
    the question id, the attempt id, and all HR-only metadata. The response says
    what is stored, not whether it is right.
    """

    selected_option_id: StrictPositiveInt | None
    submitted_at: datetime

    @model_validator(mode="after")
    def submitted_at_must_be_timezone_aware(
        self,
    ) -> "CandidateAnswerSubmissionResponse":
        """Reject naive timestamps so an offset is never guessed at the boundary."""

        if self.submitted_at.tzinfo is None or self.submitted_at.utcoffset() is None:
            raise ValueError("submitted_at must be timezone-aware")
        return self