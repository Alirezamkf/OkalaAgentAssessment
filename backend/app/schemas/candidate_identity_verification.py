"""Candidate identity-verification request and response contracts (Issue #87).

Scope
-----
This module defines the *shape* of the candidate identity-verification exchange
and nothing else. It performs no database access, no candidate lookup, and no
identity comparison: resolving the invitation token to a Candidate, deciding
whether the supplied identifiers match, counting failed attempts, and applying
the lockout all belong to the verification service (Issue #85 and its siblings).

The rules governing this contract:

* HR records a name and at least one of email or phone for every candidate. The
  candidate re-enters at least one registered identifier. Any single registered
  identifier is sufficient: email alone, phone alone, or either one of the two
  when both were registered. If the candidate submits both and HR registered
  both, both must match. Email is compared case-insensitively. The link alone
  does not prove identity, and the error message must not say which field was
  wrong.
* Section 9 (page 12): an incorrect identity produces a generic "no match"
  message, and after five failures the link locks for fifteen minutes.
* NFR-08 (page 13): support logs never contain the full link token.
* NFR-10 (page 13): English status names live in data and reports only; the
  user-facing wording is Persian and belongs to the Frontend.

Product-rule note: this contract intentionally departs from the stricter reading
of FR-12 (page 7), section 5.2 step 3 (page 4) and DD-04 (page 16), which
required every registered identifier to be re-entered and, when both were
registered, required both to match. The current product requirement allows a
candidate with both on record to sign in with either one alone, while still
requiring every submitted identifier to match and still failing closed on
unusable stored data.

Why the token is not validated by a model-level validator
---------------------------------------------------------
The invitation token is a bearer credential. Pydantic v2 echoes the offending
input in a validation error, and for a model-level (``mode="after"``) validator
that input is the *entire request body*. FastAPI serialises ``exc.errors()``
straight into the 422 response, so a cross-field rule implemented as a model
validator would copy the raw token into the response body and, through request
logging, into the logs. ``hide_input_in_errors`` does not prevent this, because
the echo is produced by FastAPI's handler rather than by Pydantic's message.

The token field deliberately uses ``SkipValidation[str]``: Pydantic must not
validate its value or echo it in a 422 response, even for malformed, overlong,
or non-string input. The plain ``normalize_identity_contact`` function validates
the token and cross-field rules after model construction, raising a fixed domain
error with no user input. The caller must invoke this function before using the
token or its normalized contact values.

This is a deliberate departure from ``CandidateRegistrationRequest``, which does
use a model validator. That schema carries no credential, so the echo is
harmless there; here it would be a token disclosure.
"""

from dataclasses import dataclass
from enum import Enum

import phonenumbers
from pydantic import EmailStr, Field, SkipValidation, field_validator

from app.schemas.base import StrictModel
from app.services.candidate_identity import (
    InvalidPhoneNumberError,
    normalize_email,
    normalize_phone,
)

# A generated token is ``secrets.token_urlsafe(32)``: 43 URL-safe Base64
# characters. The bound is generous so the contract does not have to change if
# the generator's width does, while still rejecting absurd input.
MIN_TOKEN_LENGTH = 16
MAX_TOKEN_LENGTH = 512

# The URL-safe Base64 alphabet emitted by ``secrets.token_urlsafe``. Anything
# outside it is malformed rather than merely unknown, so it is refused before a
# lookup is attempted.
_TOKEN_ALPHABET = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
)


class CandidateIdentityInputError(ValueError):
    """Raised when verification input is structurally valid but unusable.

    The message is a fixed, non-revealing string. It never contains the token,
    an email, a phone number, or a candidate identifier, so it is safe to log
    and safe to surface as a generic client error.
    """


class CandidateIdentityVerificationRequest(StrictModel):
    """A candidate's attempt to prove identity for one invitation.

    Fields
    ------
    ``token``
        The exam-specific invitation bearer token. It is the only credential in
        this contract: it identifies the invitation, and through the invitation
        the global Candidate and the target exam. No candidate database id, no
        ``candidate_code``, and no exam id is accepted, because the PRD makes
        none of them an authentication factor (FR-09, FR-12; Issue #85 notes).

    ``email`` / ``phone``
        The contact identifiers the candidate re-enters. Both are optional at
        this layer because the approved combinations depend on what HR actually
        registered: email only, phone only, or both. At least one is required,
        and any one registered identifier is sufficient to verify; when the
        candidate submits both, both must match. The "at least one" half is
        enforced by ``normalize_identity_contact``.

    ``phone_region``
        Optional ISO 3166-1 alpha-2 region, needed only for a national-format
        phone number. A national number with no region is refused rather than
        guessed, matching ``CandidateRegistrationRequest`` and the Issue #87
        requirement not to assume a country.

    Unknown fields are rejected, which is what refuses ``candidate_id`` and
    ``candidate_code`` without naming them anywhere in the contract.
    """

    token: SkipValidation[str]
    email: EmailStr | None = None
    phone: str | None = Field(default=None, max_length=50)
    phone_region: str | None = None

    @field_validator("email")
    @classmethod
    def normalize_email_value(cls, value: EmailStr | None) -> EmailStr | None:
        """Case-fold the email, as FR-12 requires a case-insensitive comparison."""

        if value is None:
            return None
        return str(value).strip().casefold()

    @field_validator("phone")
    @classmethod
    def validate_phone_shape(cls, value: str | None) -> str | None:
        """Reject a blank phone; canonicalization is a cross-field concern.

        Only the shape is checked here. Whether the number is valid, and which
        region to parse it under, depends on ``phone_region``, so that decision
        belongs to ``normalize_identity_contact``.
        """

        if value is None:
            return None

        phone = value.strip()
        if not phone:
            raise ValueError("Phone must not be blank")
        return phone

    @field_validator("phone_region")
    @classmethod
    def normalize_region(cls, value: str | None) -> str | None:
        """Validate the region code the same way the registration schema does."""

        if value is None:
            return None

        region = value.strip().upper()
        if len(region) != 2:
            raise ValueError("Phone region must be a two-letter country code")
        if region not in phonenumbers.SUPPORTED_REGIONS:
            raise ValueError("Unsupported phone region")
        return region


@dataclass(frozen=True)
class NormalizedIdentityContact:
    """Canonical contact identifiers ready for comparison.

    Both values are already in the form the Candidate record stores: a
    case-folded email and an E.164 phone. The verification service compares
    these against the persisted record; this module never does.
    """

    email: str | None
    phone: str | None


def _validate_invitation_token(value: object) -> str:
    """Validate an opaque token without creating a Pydantic error containing it."""

    if not isinstance(value, str):
        raise CandidateIdentityInputError("Invalid invitation token")

    # Do not trim or otherwise normalize bearer credentials: the issued token
    # must be hashed exactly as received. Whitespace therefore makes it invalid.
    if not MIN_TOKEN_LENGTH <= len(value) <= MAX_TOKEN_LENGTH:
        raise CandidateIdentityInputError("Invalid invitation token")
    if not _TOKEN_ALPHABET.issuperset(value):
        raise CandidateIdentityInputError("Invalid invitation token")
    return value


def normalize_identity_contact(
    request: CandidateIdentityVerificationRequest,
) -> NormalizedIdentityContact:
    """Validate the approved identifier combinations and canonicalize them.

    Enforces the rules that span more than one field, which cannot be expressed
    as a field-level validator without echoing the token in a 422 body:

    * At least one of email or phone is required (FR-12, DD-04).
    * A phone region is meaningless without a phone number.
    * A national-format number requires an explicit region; no country calling
      code is guessed (Issue #87, and the same rule as
      ``CandidateRegistrationRequest``).
    * The phone must be a valid number, canonicalized through the single shared
      ``candidate_identity.normalize_phone`` utility so verification compares
      exactly what registration stored.

    Returns:
        The canonical email and phone, either of which may be ``None``.

    Raises:
        CandidateIdentityInputError: The combination is unusable. The message is
            fixed and carries no token, contact value, or candidate identifier.
    """

    _validate_invitation_token(request.token)

    if request.email is None and request.phone is None:
        raise CandidateIdentityInputError(
            "At least one of email or phone is required"
        )

    if request.phone is None:
        if request.phone_region is not None:
            raise CandidateIdentityInputError("Phone region requires a phone number")
        return NormalizedIdentityContact(
            email=normalize_email(str(request.email)) if request.email else None,
            phone=None,
        )

    if not request.phone.startswith("+") and request.phone_region is None:
        raise CandidateIdentityInputError(
            "A phone region is required for national-format phone numbers"
        )

    try:
        canonical_phone = normalize_phone(request.phone, region=request.phone_region)
    except InvalidPhoneNumberError as error:
        raise CandidateIdentityInputError("Invalid phone number") from error

    return NormalizedIdentityContact(
        email=normalize_email(str(request.email)) if request.email else None,
        phone=canonical_phone,
    )


class CandidateIdentityVerificationOutcome(str, Enum):
    """The results this exchange may report.

    There is deliberately no "email mismatch" or "phone mismatch" member: FR-12
    and section 9 require one generic no-match message so the response cannot be
    used to probe which identifier is registered. There is also no
    "candidate not found" member, because section 9 requires an invalid link to
    look identical whether or not a candidate exists.

    ``LOCKED`` is the FR-11 fifteen-minute lockout. It is reported separately
    from ``MISMATCH`` so the Frontend can show the candidate the lock guidance
    and stop accepting submissions, instead of inviting a retry that cannot
    succeed. It reveals only that the link is temporarily restricted and for how
    long; it never says which identifier was wrong, whether a candidate exists,
    or how many attempts were made.

    The values are English status names, which NFR-10 confines to data and
    reports; the Frontend renders the Persian wording.
    """

    VERIFIED = "Verified"
    MISMATCH = "Mismatch"
    LOCKED = "Locked"


class CandidateIdentityVerificationResponse(StrictModel):
    """Minimal, privacy-safe result of an identity-verification attempt.

    Deliberately absent: the candidate database id, ``candidate_code``, the
    invitation token or its digest, the stored email or phone, the exam or
    invitation id, questions, options, answer keys, scores, and any indication
    of which identifier failed.

    ``outcome`` is what makes FR-12's "the error message does not say which
    field is wrong" a property of the type rather than a convention a future
    caller could break: there is no field to put that detail in.

    ``retry_after_seconds`` is present only with ``Locked``. It is the remaining
    lockout duration measured on the authoritative server clock, so the
    Frontend can count down without trusting a browser clock and can re-sync
    from the next response. It is ``None`` for every other outcome, which keeps
    the field from becoming a channel for anything else.
    """

    outcome: CandidateIdentityVerificationOutcome
    retry_after_seconds: int | None = None
