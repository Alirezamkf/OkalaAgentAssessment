"""Candidate assessment-start contracts (Issue #109).

Scope
-----
This module defines the *shape* of the assessment-start exchange and nothing
else. It performs no database access, no invitation lookup, no attempt creation,
and no state transition. Resolving the invitation token, deciding whether the
attempt may start, creating or transitioning the ``AssessmentAttempt``, and
computing the deadline all belong to the start service (a later issue).

The approved PRD governs this contract:

* Section 5.2 (page 4): the candidate flow order is fixed. Identity (step 3),
  consent (step 4), camera and screen checks (step 5), and only then the start
  (step 6). Nothing before step 6 may deliver a question.
* Section 5.3 (page 5): ``Not Started`` to ``In Progress`` is only possible
  inside the link window; the per-candidate server deadline is the authority for
  the end of the attempt even if the link window closes earlier; the initial
  deadline is the server start time plus the exam duration; closing the browser
  or losing connectivity allows re-entry with the same link while the attempt is
  ``In Progress`` and before the deadline, and the remaining time is not reset.
* Section 6.2 (page 5): ``In Progress`` means the attempt has started and the
  deadline has not expired. Every other state is terminal or not yet started.
* FR-10 (page 7): outside the link window no new attempt starts and no question
  or option is sent.
* FR-13 (page 7): until a successful transition to ``In Progress``, no question,
  option, question image, or answer key is sent to the candidate's browser.
* FR-16 (page 8): the Start button is inactive unless browser, window, identity,
  consent, camera, and screen sharing are all established.
* FR-17 (page 8): the remaining time comes from the server deadline; the local
  timer is display-only and is not the authority for the final record.
* Section 9 (page 12): an invalid link produces one uniform message without
  revealing whether a candidate exists.
* NFR-08 (page 13): support logs never contain the full link token.
* NFR-10 (page 13): English status names live in data and reports only; the
  user-facing wording is Persian and belongs to the Frontend.

Why there is no failure outcome in this contract
------------------------------------------------
Issue #109 asks for "structured outcomes for invalid invitations, incomplete
prerequisites, unavailable assessment windows, and attempts that cannot be
started". That request cannot be satisfied as written without breaching the PRD,
so the failure half of it is deliberately not modelled here.

A public outcome that separates "invalid invitation" from "prerequisites
incomplete" from "window unavailable" is an oracle. Section 9 (page 12) requires
an invalid link to produce one uniform message "without asking whether a
candidate exists", and FR-12 (page 7) forbids an error that names which check
failed. A caller holding a guessed token could otherwise learn that the token is
genuine, that the exam was cancelled, that the candidate failed identity, or that
the window has not opened, purely from the shape of the refusal. The two existing
candidate endpoints already resolve this the same way: identity verification
(Issue #91) returns a single generic ``Mismatch`` for a wrong identifier, an
unusable invitation, and an active lockout alike, and consent submission (Issue
#98) returns one fixed 409 for every refusal.

The frontend does not need the distinction from *this* endpoint either. The
invitation validation contract (Issue #85/#86) already returns the
distinguishable outcomes and the scheduling metadata the candidate screens
render, so the guidance a candidate sees comes from that dedicated, deliberately
public contract rather than from the start operation. The start operation
therefore models only the two successful outcomes and leaves every refusal to the
transport layer's single generic error.

Why the request is token-only
-----------------------------
The invitation token is the only credential. It identifies the invitation, and
through the invitation the Candidate and the target exam. No candidate database
id, ``candidate_code``, exam id, invitation id, identity-verification flag,
consent flag, or client-supplied timestamp is accepted, because the PRD makes
none of them an authentication factor (FR-09, FR-12) and because FR-16 makes
readiness a *server-side* conclusion: a client that could assert "identity
verified" or "consent given" would be replacing the backend's own checks with its
own claim, which the Issue #109 notes explicitly forbid.

Why the token is not validated by a model-level validator
---------------------------------------------------------
The invitation token is a bearer credential, exactly as in the identity
verification (Issue #87) and consent (Issue #93) contracts. Pydantic v2 echoes
the offending input in a validation error, and for a model-level
(``mode="after"``) validator that input is the *entire request body*. FastAPI
serialises ``exc.errors()`` straight into the 422 response, so a cross-field rule
implemented as a model validator would copy the raw token into the response body
and, through request logging, into the logs. ``hide_input_in_errors`` does not
prevent this, because the echo is produced by FastAPI's handler rather than by
Pydantic's message.

The token field therefore uses ``SkipValidation[str]``, and the plain
``validate_assessment_start_request`` function checks the token shape after model
construction, raising a fixed domain error with no user input in it.
"""

from datetime import datetime
from enum import Enum
from typing import Annotated, Iterator, Literal
from uuid import UUID

from pydantic import (
    Field,
    SkipValidation,
    StrictInt,
    field_validator,
    model_validator,
)

from app.models.assessment_attempt import AttemptStatus
from app.schemas.base import StrictModel

# A generated token is ``secrets.token_urlsafe(32)``: 43 URL-safe Base64
# characters. The bounds match the identity verification and consent contracts so
# all three candidate-facing bearer contracts refuse the same malformed input.
#
# These are defined locally rather than imported from those modules on purpose: a
# start contract that imported the consent contract's constants would couple two
# unrelated exchanges, and the two existing contracts already keep their own
# copies. Sharing one definition across all three is a worthwhile cleanup, but it
# belongs to a refactor that touches those modules, not to this issue.
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512

# The URL-safe Base64 alphabet emitted by ``secrets.token_urlsafe``. Anything
# outside it is malformed rather than merely unknown, so it is refused before a
# lookup is attempted.
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)

# A real positive integer, with no coercion.
#
# ``PositiveInt`` would accept ``True`` (as ``1``) and ``"17"`` (as ``17``), so a
# boolean or a string could stand in for the attempt identifier. This mirrors
# ``StrictPositiveInt`` in ``exam_template_question_update``, which exists for the
# same reason: a database identifier is not a coercion target.
StrictPositiveInt = Annotated[StrictInt, Field(gt=0)]

# The bearer token, kept out of ``repr()``.
#
# ``SkipValidation`` has to be the field's annotation, and the redaction cannot be
# ``Field(repr=False)``: on a ``SkipValidation`` field Pydantic ignores that
# attribute and warns that it has no effect, so the token would stay visible in
# any logged model. The redaction is therefore an explicit ``__repr_args__``
# override on the request model. Without it the repr reads
# ``CandidateAssessmentStartRequest(token='A1b2...')``.
_UnvalidatedToken = Annotated[str, SkipValidation]


class CandidateAssessmentStartInputError(ValueError):
    """Raised when a start request is structurally valid but unusable.

    The message is a fixed, non-revealing string. It never contains the token, a
    candidate identifier, or an exam identifier, so it is safe to log and safe to
    surface as a generic client error.
    """


class CandidateAssessmentStartRequest(StrictModel):
    """A candidate's request to start, or resume, their assessment.

    Fields
    ------
    ``token``
        The exam-specific invitation bearer token, and the only credential in
        this contract.

    Unknown fields are rejected, which is what refuses a smuggled
    ``candidate_id``, ``exam_id``, ``invitation_id``, ``identity_verified``,
    ``consent_accepted``, ``started_at``, or ``deadline_at`` without naming any
    of them in the contract.

    The token is kept out of ``repr()`` and therefore out of any log line or error
    message that renders the model, so NFR-08 (page 13) holds for the credential
    even when the request object is logged wholesale. ``model_dump()`` still
    returns it, because the service has to hash it; the protection is aimed at the
    representations that get logged, not at the one that gets used.
    """

    token: _UnvalidatedToken = Field(
        description="Invitation bearer token. The only accepted credential.",
    )
    session_id: UUID
    session_generation: Annotated[StrictInt, Field(ge=1)]

    def __repr_args__(self) -> "Iterator[tuple[str, object]]":
        """Render every field except the bearer credential."""

        for name, value in super().__repr_args__():
            if name != "token":
                yield name, value


class CandidateAssessmentStartOutcome(str, Enum):
    """The two successful results of a start request.

    ``STARTED`` means this call moved the attempt from ``Not Started`` to
    ``In Progress`` and the server clock produced the start and deadline.

    ``RESUMED`` means the attempt was already ``In Progress`` and is still
    eligible, so the candidate is re-entering the same attempt (section 5.3,
    page 5). The original ``started_at`` and ``deadline_at`` are returned
    unchanged; re-entry does not restart the clock or reset the remaining time.

    The distinction is public because the frontend legitimately needs it: a
    resumed attempt must not replay the "your timer starts now" presentation, and
    section 5.3 makes the remaining time authoritative. It reveals nothing about
    the candidate, the exam, or a prerequisite, because both members describe an
    attempt the caller has already proven access to.

    These are internal status names in the NFR-10 (page 13) sense: the candidate
    never sees the English word, only the Persian wording the Frontend renders.
    """

    STARTED = "Started"
    RESUMED = "Resumed"


class CandidateAssessmentStartResponse(StrictModel):
    """Confirmation that an attempt is running, with its authoritative clock.

    Fields
    ------
    ``outcome``
        Whether this call started the attempt or resumed one already running.

    ``attempt_id``
        The assessment attempt identifier, so the frontend can address the
        attempt in later calls. It is the attempt's own id, not the candidate's
        or the invitation's, and it is the only database identifier exposed.

    ``status``
        Always ``In Progress``. Typed as ``Literal[AttemptStatus.IN_PROGRESS]``
        so no other state is representable: section 6.2 (page 5) makes
        ``In Progress`` the only state in which an attempt is running, and every
        other state is either not yet started or terminal and cannot be
        restarted. A response that could carry ``Submitted`` or ``Timed Out``
        would describe a failed start as a success.

    ``started_at``
        The server-recorded start instant. FR-17 (page 8) makes the server the
        authority for the attempt clock, so this value comes from the server and
        never from the request.

    ``deadline_at``
        The server-recorded deadline. Section 5.3 (page 5) defines it as the
        server start time plus the exam duration, and makes it authoritative for
        the end of the attempt even when the link window closes earlier.

    Both timestamps must be timezone-aware. A naive timestamp would leave the
    offset to be guessed by whoever reads it, which is the same rule the consent,
    exam-creation, and staff-authentication contracts already enforce.

    Deliberately absent: the candidate database id, ``candidate_code``, the
    stored email or phone, the exam and invitation ids, the invitation token or
    its digest, the consent wording and its version, every score, and the first
    question. FR-13 (page 7) forbids sending any question, option, question
    image, or answer key before the attempt has validly entered ``In Progress``,
    and question delivery is a separate operation that stays outside this issue.
    """

    outcome: CandidateAssessmentStartOutcome
    attempt_id: StrictPositiveInt
    status: Literal[AttemptStatus.IN_PROGRESS]
    started_at: datetime
    deadline_at: datetime
    remaining_seconds: Annotated[StrictInt, Field(ge=0)]

    @field_validator("started_at", "deadline_at")
    @classmethod
    def timestamps_must_be_timezone_aware(cls, value: datetime) -> datetime:
        """Reject naive timestamps so an offset is never guessed at the boundary."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Attempt timestamps must be timezone-aware")
        return value

    @model_validator(mode="after")
    def deadline_must_follow_the_start(self) -> "CandidateAssessmentStartResponse":
        """Refuse a deadline that does not follow the start instant.

        Section 5.3 (page 5) fixes the deadline as the server start time plus the
        exam duration, and FR-08 (page 7) bounds that duration at 20 to 25
        minutes, so a real attempt always has ``deadline_at > started_at``. This
        check is a contract invariant rather than a calculation: it catches a
        swapped or mis-sourced field before the frontend renders a negative
        remaining time. It performs no arithmetic and derives no deadline.
        """

        if self.deadline_at <= self.started_at:
            raise ValueError("deadline_at must be after started_at")
        return self


class CandidateAssessmentPrepareResponse(StrictModel):
    """Minimal confirmation that an attempt is prepared but not started."""

    attempt_id: StrictPositiveInt
    status: Literal[AttemptStatus.NOT_STARTED]


def validate_assessment_start_request(
    request: CandidateAssessmentStartRequest,
) -> str:
    """Validate the invitation token of a start request.

    The request type carries no other rule, so this function only has to check
    the credential. It exists because the token cannot be validated inside
    Pydantic without echoing it in a 422 body; see the module docstring.

    Returns:
        The token, unchanged, ready to be hashed for the invitation lookup. It is
        not trimmed: the issued token must be hashed exactly as received, so
        surrounding whitespace makes it invalid rather than merely untidy.

    Raises:
        CandidateAssessmentStartInputError: The token is not a usable bearer
            credential. The message is fixed and carries no token, contact value,
            or candidate identifier.
    """

    token = request.token

    if not isinstance(token, str):
        raise CandidateAssessmentStartInputError("Invalid invitation token")
    if not MIN_TOKEN_LENGTH <= len(token) <= MAX_TOKEN_LENGTH:
        raise CandidateAssessmentStartInputError("Invalid invitation token")
    if not _TOKEN_ALPHABET.issuperset(token):
        raise CandidateAssessmentStartInputError("Invalid invitation token")

    return token
