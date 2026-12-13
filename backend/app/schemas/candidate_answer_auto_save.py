"""Transport envelope for candidate answer auto-save (Issue #129).

Scope
-----
This module defines the *shape* of the HTTP body the candidate answer endpoint
accepts, and nothing else. It performs no database access, no invitation lookup,
no option-membership check, no current-question check, and no persistence. Every
one of those decisions belongs to Issue #128's ``save_candidate_answer``, which
this envelope is handed to unchanged.

Why an envelope, and not a widened #127 contract
------------------------------------------------
Issue #127's ``CandidateAnswerSubmissionRequest`` is the approved answer
submission contract, and Issue #128's service takes it as its only request
argument. It is deliberately selection-only: its docstring states that the
invitation token "arrives through the transport credential context ... not as a
second body field". Issue #129 is what supplies that context, and it cannot do
so by adding a field to #127's model without editing a merged contract.

The envelope therefore carries the two things the exchange needs and nothing
more: the invitation bearer token, and the #127 submission nested unchanged
under ``answer``. The nested model is the approved contract itself, not a copy
or a re-declaration, so the selection-XOR-clear rule, the refusal of an explicit
null, the refusal of a non-boolean ``clear``, the refusal of a smuggled
``attempt_id``, ``exam_question_id``, ``is_correct``, or ``score``, and the
strict non-coercing option identifier all apply here without being restated.
A second, looser copy of those rules at the transport layer is exactly the drift
this shape avoids.

Why the token is not validated by a model validator
---------------------------------------------------
The invitation token is a bearer credential, exactly as in the identity, consent,
and recording-session contracts. A model-level validator that raised on a bad
token would have its error echoed by FastAPI's 422 handler, which copies the
offending input into the response body and, through request logging, into the
logs. NFR-08 forbids a full invitation token in support logs.

The field therefore uses ``SkipValidation[str]``, and the plain
``validate_candidate_answer_auto_save_request`` function checks the token shape
after the model has parsed. That keeps the credential out of every validation
error, and it matches ``candidate_recording_session.py`` and
``candidate_consent.py`` exactly rather than inventing a third convention.

``__repr_args__`` drops the token for the same reason: a model repr reaches
debug logs and tracebacks, and a repr that carries the credential is a leak with
a delay fuse.

Why the token shape is checked here at all
------------------------------------------
The shape check is not authorization. It refuses a value that could not be a
generated token before a database lookup is spent on it, and it keeps a
non-string body from reaching the service's own defensive guard. Whether the
token is real, unexpired, in-window, and attached to a running attempt is Issue
#85's decision, reached through Issue #128, and is never previewed here.

Why the response is #127's, unchanged
-------------------------------------
The endpoint returns ``CandidateAnswerSubmissionResponse`` as Issue #127 defines
it: the stored snapshot option identifier (``None`` after a clear) and the
server-recorded, timezone-aware submission instant. There is no envelope on the
way out, because there is nothing to add. Correctness, the answer key, any
score, the question identifier, the attempt identifier, and every HR-only field
stay unrepresentable, so a successful save confirms persistence without
disclosing anything FR-03, FR-13, or DD-19 keeps from the candidate.
"""

from typing import Annotated
from uuid import UUID
from pydantic import Field, StrictInt

from pydantic import SkipValidation

from app.schemas.base import StrictModel
from app.schemas.candidate_answer_submission import CandidateAnswerSubmissionRequest

# A generated token is ``secrets.token_urlsafe(32)``: 43 URL-safe Base64
# characters. The bounds are deliberately loose around that so a future change to
# the generator does not silently start refusing valid links, while still
# refusing an empty string or an unbounded body.
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512

# The URL-safe Base64 alphabet emitted by ``secrets.token_urlsafe``. Anything
# outside it is not a token this product could have issued.
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


class CandidateAnswerAutoSaveInputError(ValueError):
    """Raised when an answer-save request is structurally valid but unusable.

    The message is a fixed, non-revealing string. It never contains the token, a
    candidate identifier, an option identifier, question or option text, or a
    correctness flag, so it is safe to log and safe to surface as a generic
    client error.
    """


class CandidateAnswerAutoSaveRequest(StrictModel):
    """One candidate answer save, addressed by the invitation bearer token.

    Fields
    ------
    ``token``
        The exam-specific invitation bearer token. It is the only credential in
        this contract: it identifies the invitation, and through the invitation
        the Candidate, the exam, and the prepared attempt, exactly as the
        identity, consent, start, and current-question contracts do. No attempt
        id, exam id, invitation id, question id, or ``candidate_code`` is
        accepted, because none of them is an authentication factor (FR-09,
        FR-12) and accepting one would let a caller aim a write at a target it
        chose.

    ``answer``
        The Issue #127 submission contract, nested unchanged. It carries either
        a snapshot ``ExamQuestionOption`` identifier or an explicit
        ``clear: true``, never both and never neither, and it refuses every
        unknown field. The question the answer belongs to is not part of this
        body and cannot be: Issue #128 resolves it from the attempt's own
        persisted current position.

    Unknown fields are rejected at both levels, which is what refuses a smuggled
    ``attempt_id``, ``exam_question_id``, ``position``, ``is_correct``, or
    ``score`` without naming any of them in the contract.
    """

    token: Annotated[str, SkipValidation]
    session_id: UUID
    session_generation: Annotated[StrictInt, Field(ge=1)]
    answer: CandidateAnswerSubmissionRequest

    def __repr_args__(self):
        """Yield every field except the credential.

        A repr reaches debug logs and tracebacks, and NFR-08 forbids a full
        invitation token in support logs, so the token is dropped here rather
        than trusted not to be printed.
        """

        for name, value in super().__repr_args__():
            if name != "token":
                yield name, value


def validate_candidate_answer_auto_save_request(
    request: CandidateAnswerAutoSaveRequest,
) -> str:
    """Validate the bearer token shape and return the token to present.

    This is a shape check, not an authorization decision. It refuses a value
    that could not be a token this product issued, before any database work is
    spent on it. Whether the token resolves to a usable, running attempt is
    Issue #85's decision, reached through Issue #128's service, and is never
    previewed or second-guessed here.

    Args:
        request: The parsed envelope.

    Returns:
        The raw token, unchanged, for the service to validate.

    Raises:
        CandidateAnswerAutoSaveInputError: The token is not a string, is outside
            the accepted length bounds, or contains a character outside the
            URL-safe Base64 alphabet. The message is fixed and carries no part
            of the submitted value.
    """

    token = request.token
    if (
        not isinstance(token, str)
        or not MIN_TOKEN_LENGTH <= len(token) <= MAX_TOKEN_LENGTH
        or not _TOKEN_ALPHABET.issuperset(token)
    ):
        raise CandidateAnswerAutoSaveInputError("Invalid answer submission")

    return token
