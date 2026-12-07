"""Issue #131: the candidate next-question navigation response contract.

This module defines one response envelope and nothing else. It carries no
business rule, no database access, and no decision about whether a navigation is
permitted: Issue #130 decides that, Issue #124 performs the read, and the route
in ``app.api.v1.candidates`` adapts the two into this shape.

Why an envelope rather than the bare question
---------------------------------------------
A navigation response has to answer two questions the question payload cannot
answer on its own: where the candidate now is, and whether they have reached the
end. ``CandidateQuestion`` already carries a ``position``, but that field
describes the question's place in the attempt's order; it is not a navigation
receipt, and reusing it as one would make the client infer "did I advance?" from
a field that means something else. ``is_final`` has no home in the question
contract at all, and adding it there would change a merged schema (#121) that
other routes already depend on. The envelope keeps ``CandidateQuestion``
untouched and states the navigation outcome explicitly.

What is deliberately absent
---------------------------
No attempt identifier, no invitation identifier, no exam or candidate
identifier, no correct-option identifier, no answer key, no score, no
correctness flag, and no HR-only metadata. FR-03 and FR-13 of the approved PRD
keep the answer key and score from the candidate, and DD-19 keeps the score
hidden even from the candidate's own result. The nested ``CandidateQuestion``
already enforces its own allowlist, so this envelope cannot widen what the
candidate sees: it can only add the two navigation fields above.

The raw invitation token is not a field here, and must never become one. It is
the credential the request presents, and NFR-08 forbids it reaching a response
body or a support log.
"""

from pydantic import PositiveInt

from app.schemas.base import StrictModel
from app.schemas.candidate_question import CandidateQuestion

__all__ = ["CandidateNextQuestionResponse"]


class CandidateNextQuestionResponse(StrictModel):
    """The outcome of one successful navigation, as the candidate sees it.

    ``position`` is the attempt's persisted current position *after* the
    advance, read back from the database rather than computed by the client or
    assumed by this schema. It is one-based, matching ``AttemptQuestionOrder``
    and ``CandidateQuestion.position``.

    ``is_final`` reports whether the question in this response is the last one
    in the attempt's persisted order. It is what lets a client decide between
    offering "Next" and offering "Finish" without guessing from a count it does
    not have. It is not a submission signal: reaching the final question does
    not submit the attempt (FR-07, FR-22), and this field changes no state.

    ``question`` is the existing candidate-facing contract, unchanged. It is
    nested rather than flattened so that #121's schema stays the single
    definition of what a candidate may see about a question.
    """

    position: PositiveInt
    is_final: bool
    question: CandidateQuestion
