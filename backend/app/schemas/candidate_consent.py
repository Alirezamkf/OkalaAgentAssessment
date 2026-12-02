"""Candidate recording-consent submission contracts (Issue #93).

Scope
-----
This module defines the *shape* of the consent submission exchange and nothing
else. It performs no database access, no invitation lookup, and no persistence:
resolving the invitation token, refusing a second consent for the same
invitation, and writing the ``CandidateConsent`` row all belong to the consent
service (a later issue).

The approved PRD governs this contract:

* Section 5.2 step 4 (page 4): the consent text is shown, and rejecting it stops
  the flow. Recording and questions never start, and the attempt stays
  ``Not Started``. Acceptance is therefore the only decision that can reach the
  backend at all.
* FR-15 (page 7): before recording, the text is shown with an identified
  version, and acceptance is stored with its time and text version. Rejection
  stops the start.
* Section 9 (page 12): a rejected consent means the start and the recording stop
  and the attempt stays ``Not Started``.
* Section 11.3 item 4 (page 13): a rejected consent produces no recording.
* FR-16 (page 8): the start button stays inactive while consent is not
  established, so consent is a prerequisite of the start, not of the identity
  check.
* NFR-08 (page 13): support logs never contain the full link token.
* NFR-10 (page 13): English status names live in data and reports only; the
  user-facing wording is Persian and belongs to the Frontend.
* DD-15 (page 18): the consent text is a default implementation assumption, not
  a final legal text, and it is maintained and displayed by the Frontend.

Why there is no rejection field
-------------------------------
The request has no ``accepted: bool`` and no ``decision`` enum. A boolean or an
enum with a negative member would make "the candidate declined" a representable
request, and a representable request is a submit-able one. FR-15, section 9, and
section 11.3 item 4 all describe rejection as a frontend-only interaction that
produces no recording and no persisted decision, so the type must not be able to
carry one.

``accepted`` is instead ``Literal[True]``: the field exists so the submission is
an explicit affirmative act rather than an empty POST, and the only value it can
hold is ``True``. ``False``, ``0``, ``"true"``, ``"yes"``, and ``null`` are all
rejected. ``1`` is accepted because Python's ``True == 1``; that is a property of
the language, not a second decision the contract offers.

Why the token is not validated by a model-level validator
---------------------------------------------------------
The invitation token is a bearer credential, exactly as in the identity
verification contract (Issue #87). Pydantic v2 echoes the offending input in a
validation error, and for a model-level (``mode="after"``) validator that input
is the *entire request body*. FastAPI serialises ``exc.errors()`` straight into
the 422 response, so a cross-field rule implemented as a model validator would
copy the raw token into the response body and, through request logging, into the
logs. ``hide_input_in_errors`` does not prevent this, because the echo is
produced by FastAPI's handler rather than by Pydantic's message.

The token field therefore uses ``SkipValidation[str]``, and the plain
``validate_consent_submission`` function checks the token shape after model
construction, raising a fixed domain error with no user input in it.

Why the request carries no consent text or version
--------------------------------------------------
FR-15 requires the acceptance to be stored with the version of the text that was
shown. Issue #93 forbids the request and response schemas from carrying the
consent wording, a consent text version, or a content identifier, and DD-15
places the text itself in the Frontend. Both are satisfied by keeping the
version out of the *client-supplied* contract: a version the client chooses is a
version the client can forge, so the version recorded with an acceptance must be
the server's own knowledge of the text it served, not a value in this payload.
Recording that version is the persistence issue's job; this module neither
accepts nor invents one.
"""

from datetime import datetime
from typing import Literal

from pydantic import Field, SkipValidation, field_validator

from app.schemas.base import StrictModel

# A generated token is ``secrets.token_urlsafe(32)``: 43 URL-safe Base64
# characters. The bounds match the identity verification contract so both
# candidate-facing bearer contracts refuse the same malformed input.
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512

# The URL-safe Base64 alphabet emitted by ``secrets.token_urlsafe``. Anything
# outside it is malformed rather than merely unknown, so it is refused before a
# lookup is attempted.
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


class CandidateConsentInputError(ValueError):
    """Raised when a consent submission is structurally valid but unusable.

    The message is a fixed, non-revealing string. It never contains the token, a
    candidate identifier, a consent text, or a consent version, so it is safe to
    log and safe to surface as a generic client error.
    """


class CandidateConsentSubmissionRequest(StrictModel):
    """A candidate's affirmative recording consent for one invitation.

    Fields
    ------
    ``token``
        The exam-specific invitation bearer token. It is the only credential in
        this contract: it identifies the invitation, and through the invitation
        the Candidate and the target exam. No candidate database id, no
        ``candidate_code``, no exam id, and no invitation id is accepted,
        because the PRD makes none of them an authentication factor (FR-09,
        FR-12) and the identity verification contract already refuses them.

    ``accepted``
        The affirmative decision, and the only value it can hold. See the module
        docstring for why rejection is not representable here.

    One submission covers both recording sources. FR-15 and section 11.3 item 5
    describe webcam and screen recording as one consented act, and Issue #93
    forbids separate webcam and screen consent fields, so there is no
    ``webcam``, ``screen``, ``camera``, or ``screen_share`` field to submit
    separately.

    Unknown fields are rejected, which is what refuses a smuggled
    ``consent_version``, ``consent_text``, or ``candidate_id`` without naming
    them anywhere in the contract.
    """

    token: SkipValidation[str]
    accepted: Literal[True] = Field(
        description="Affirmative consent. The only accepted value is true."
    )

    @field_validator("accepted", mode="before")
    @classmethod
    def accepted_must_be_a_real_boolean(cls, value: object) -> object:
        """Refuse non-boolean truthy stand-ins for the decision.

        ``Literal[True]`` alone would accept ``1`` (``True == 1`` in Python) and
        would also accept a truthy value that Pydantic's bool coercion turns into
        ``True``. A consent decision is not a coercion target, so only an actual
        boolean ``True`` is allowed through; everything else reaches the literal
        check unchanged and is rejected there.
        """

        if isinstance(value, bool):
            return value
        raise ValueError("Consent must be submitted as the boolean true")


class CandidateConsentSubmissionResponse(StrictModel):
    """Confirmation that an affirmative consent was accepted and persisted.

    Fields
    ------
    ``accepted``
        Always ``True``. The field exists so the response states the outcome
        rather than implying it from a 2xx status, and it is typed the same way
        as the request so a caller cannot read a rejection out of it.

    ``accepted_at``
        The server-recorded acceptance instant. FR-15 stores acceptance with its
        time, and section 9 and NFR-04 make the server the authority for
        attempt-affecting times, so this value comes from the server clock and
        never from the request. It must be timezone-aware: a naive timestamp
        would leave the offset to be guessed by whoever reads it, which is the
        same rule ``ExamCreateRequest`` and ``StaffAuthenticationResponse``
        already enforce.

    Deliberately absent: the candidate database id, ``candidate_code``, the
    invitation token or its digest, the stored email or phone, the exam,
    invitation or consent row id, the consent text, its version, and its content
    identifier. Issue #93 asks for confirmation plus the server timestamp and
    forbids the rest, and a response that carried the text version would let a
    client observe the versioning scheme the Frontend owns.
    """

    accepted: Literal[True]
    accepted_at: datetime

    @field_validator("accepted_at")
    @classmethod
    def accepted_at_must_be_timezone_aware(cls, value: datetime) -> datetime:
        """Reject naive timestamps so an offset is never guessed at the boundary."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("accepted_at must be timezone-aware")
        return value


def validate_consent_submission(request: CandidateConsentSubmissionRequest) -> str:
    """Validate the invitation token of a consent submission.

    The affirmative-decision rule is already a property of the request type, so
    this function only has to check the credential. It exists because the token
    cannot be validated inside Pydantic without echoing it in a 422 body; see the
    module docstring.

    Returns:
        The token, unchanged, ready to be hashed for the invitation lookup. It is
        not trimmed: the issued token must be hashed exactly as received, so
        surrounding whitespace makes it invalid rather than merely untidy.

    Raises:
        CandidateConsentInputError: The token is not a usable bearer credential.
            The message is fixed and carries no token, contact value, or
            candidate identifier.
    """

    token = request.token

    if not isinstance(token, str):
        raise CandidateConsentInputError("Invalid invitation token")
    if not MIN_TOKEN_LENGTH <= len(token) <= MAX_TOKEN_LENGTH:
        raise CandidateConsentInputError("Invalid invitation token")
    if not _TOKEN_ALPHABET.issuperset(token):
        raise CandidateConsentInputError("Invalid invitation token")

    return token
