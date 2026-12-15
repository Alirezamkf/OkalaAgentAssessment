"""Issue #88: verify a candidate's identity for one exam invitation.

The service answers a single question: does the contact information a candidate
just submitted match the global Candidate record reachable through the exact
invitation token presented?

Resolution path
---------------
The Candidate is never looked up from anything the candidate supplies except the
invitation token. ``validate_invitation_token`` (Issue #85) hashes the token,
finds the one ``ExamInvitation`` carrying that digest, and resolves the Candidate
and Exam through that invitation's foreign keys. This service then compares
against *that* Candidate. There is no email-only or phone-only lookup, no
``candidate_code`` selector, and no candidate database id in the request
contract, so a caller cannot point the comparison at a different record.

Rules enforced here
-------------------
* Any one registered contact identifier is sufficient to prove identity: if HR
  registered email only, a matching email verifies; if HR registered phone only,
  a matching phone verifies; if HR registered both, either one alone verifies.
* If the candidate submits both identifiers and HR registered both, both must
  match. A submitted identifier that disagrees with the registered value fails
  the attempt even when the other one is correct.
* Email is compared without regard to letter case, phone numbers are compared
  in canonical E.164 form, the link alone does not prove identity, and the error
  must not say which field was wrong.
* Section 9 (page 12): an incorrect identity yields one generic no-match result,
  and an invalid link looks the same whether or not a candidate exists.
* NFR-08 (page 13): no raw token, digest, or contact value is logged or echoed.

Product-rule note
-----------------
This is a deliberate product decision that supersedes the stricter reading of
FR-12 (page 7), section 5.2 step 3 (page 4) and DD-04 (page 16), which required
every registered identifier to be re-entered and, when both were registered,
required both to match. The current requirement is that a candidate who has both
email and phone on record can sign in with either one alone. The generic
no-match outcome and the fail-closed handling of unusable stored data are
unchanged.

What this service deliberately does not do
------------------------------------------
No attempt is created, started, or modified. No failed-attempt counter is
incremented and no lockout is applied (Issue #90). No commit, rollback, or flush
is performed: the session belongs to the caller. No endpoint is defined
(Issue #91).
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.orm import Session

from app.models.candidate import Candidate
from app.schemas.candidate_identity_verification import (
    CandidateIdentityVerificationOutcome,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
    NormalizedIdentityContact,
    normalize_identity_contact,
)
from app.schemas.invitation_validation import InvitationValidationOutcome
from app.services.candidate_identity import (
    InvalidPhoneNumberError,
    is_anonymized_candidate,
    normalize_email,
    normalize_phone,
)
from app.services.invitation_validation import (
    InvitationValidationResult,
    validate_invitation_token,
)

# Invitation states in which a candidate can be asked to prove identity.
#
# ELIGIBLE is the normal start path (PRD section 5.2 step 3). IN_PROGRESS is
# included because PRD section 5.3 permits re-entry with the same link before the
# attempt deadline, and the Candidate is equally resolvable then; whether the
# re-entry flow re-asks for identity is the caller's decision, not this
# service's.
#
# Every other outcome (invalid token, not yet active, expired, cancelled,
# terminal attempt) means the invitation cannot be used to prove identity right
# now. PRD section 5.2 orders the link-window check *before* identity, so a
# candidate outside the window never reaches this step.
IDENTITY_VERIFIABLE_OUTCOMES = frozenset(
    {
        InvitationValidationOutcome.ELIGIBLE,
        InvitationValidationOutcome.IN_PROGRESS,
    }
)


@dataclass(frozen=True)
class CandidateIdentityVerificationResult:
    """The public outcome plus the invitation resolution behind it.

    ``response`` is the only part safe to serialize: it carries one generic
    outcome and nothing else.

    ``invitation`` is the Issue #85 result, kept so the caller can render the
    right guidance for an expired or cancelled link without re-validating, and
    so the lockout work in Issue #90 can tell a genuine identity failure from an
    attempt made against an unusable link. Its ORM attributes are internal and
    must never be serialized.
    """

    response: CandidateIdentityVerificationResponse
    invitation: InvitationValidationResult

    @property
    def verified(self) -> bool:
        """Whether the submitted contact details matched the resolved Candidate."""

        return (
            self.response.outcome is CandidateIdentityVerificationOutcome.VERIFIED
        )

    @property
    def identity_checked(self) -> bool:
        """Whether contact comparison actually ran for a usable invitation.

        False means the invitation could not be used, so no identity claim was
        tested. Issue #90 must not count these as failed identity attempts: a
        candidate arriving after the window closed has not guessed wrong.
        """

        return self.invitation.outcome in IDENTITY_VERIFIABLE_OUTCOMES


def _response(
    outcome: CandidateIdentityVerificationOutcome,
) -> CandidateIdentityVerificationResponse:
    return CandidateIdentityVerificationResponse(outcome=outcome)


def _registered_phone(candidate: Candidate) -> tuple[bool, str | None]:
    """Return whether a phone is registered, and its canonical form if usable.

    A stored value that cannot be canonicalized is reported as registered with
    no canonical form, so the comparison fails closed. Treating it as absent
    would let a candidate pass on email alone while a phone is still on record.
    """

    raw = candidate.phone
    if raw is None or not str(raw).strip():
        return False, None

    try:
        return True, normalize_phone(raw)
    except InvalidPhoneNumberError:
        return True, None


def _registered_identifiers_match(
    candidate: Candidate,
    submitted: NormalizedIdentityContact,
) -> bool:
    """Compare submitted contact details against the resolved Candidate.

    Rules:

    * Any one registered identifier is enough to verify. Email alone, phone
      alone, or either one of the two when both are registered all succeed.
    * Every identifier the candidate *does* submit that HR also registered must
      match. Submitting both when both are registered therefore requires both to
      be correct: a single wrong value fails the attempt even if the other is
      right.
    * A Candidate with no registered identifier cannot be verified at all.
    * An anonymized Candidate is never verifiable, even if stale identifiers
      survive on the row. Retention clears the contacts, so this is belt and
      braces, and it fails with the same generic outcome.
    * A registered phone that cannot be canonicalized fails closed: the stored
      record is unusable, so nothing verifies against it.
    * Every failure returns the same generic outcome, so the caller cannot learn
      which field was wrong.

    An identifier the Candidate does *not* have registered is ignored rather than
    rejected. Failing on extras would lock out a candidate who typed a new phone
    number while their registered email was correct, and extras cannot help an
    attacker because a registered identifier still has to match.
    """

    if is_anonymized_candidate(candidate):
        return False

    registered_email = normalize_email(candidate.email)
    phone_registered, registered_phone = _registered_phone(candidate)

    if registered_email is None and not phone_registered:
        return False

    # Fail closed: a phone on record that cannot be canonicalized makes the
    # stored identity unusable, so a matching email alone must not pass.
    if phone_registered and registered_phone is None:
        return False

    email_matches = (
        registered_email is not None
        and submitted.email is not None
        and submitted.email == registered_email
    )
    phone_matches = (
        registered_phone is not None
        and submitted.phone is not None
        and submitted.phone == registered_phone
    )

    # A submitted value for a registered field must agree with the record.
    if submitted.email is not None and registered_email is not None and not email_matches:
        return False
    if submitted.phone is not None and registered_phone is not None and not phone_matches:
        return False

    # At least one registered identifier must have been matched.
    return email_matches or phone_matches


def verify_candidate_identity(
    db: Session,
    request: CandidateIdentityVerificationRequest,
    *,
    now_fn: Callable[[], datetime] | None = None,
) -> CandidateIdentityVerificationResult:
    """Verify a candidate's identity for the invitation they presented.

    Args:
        db: Caller-owned session. Nothing is committed, rolled back, or flushed.
        request: The Issue #87 request contract. Its token is the only
            credential; ``email``, ``phone`` and ``phone_region`` are the
            identifiers to compare.
        now_fn: Injectable server-side UTC clock, forwarded to the invitation
            validation service so link-window decisions are deterministic in
            tests.

    Returns:
        A result whose ``response`` is one of the two approved generic outcomes,
        plus the invitation resolution that produced it.

    Raises:
        CandidateIdentityInputError: The submission is structurally unusable: a
            malformed token, no contact identifier at all, an ambiguous
            national-format number with no region, or an invalid number. The
            message is fixed and contains no token, contact value, or candidate
            identifier. This is an input error rather than a mismatch because
            Issue #87's ``normalize_identity_contact`` owns those rules and this
            service must not duplicate them.
    """

    # Validates the token shape and canonicalizes the contacts. Runs before any
    # database work so a malformed request costs no query.
    submitted = normalize_identity_contact(request)

    validation = validate_invitation_token(db, request.token, now_fn=now_fn)

    # An unusable invitation yields the generic mismatch. It must not reveal
    # whether a candidate or exam exists behind the token (PRD section 9).
    if validation.outcome not in IDENTITY_VERIFIABLE_OUTCOMES:
        return CandidateIdentityVerificationResult(
            response=_response(CandidateIdentityVerificationOutcome.MISMATCH),
            invitation=validation,
        )

    candidate = validation.candidate
    if candidate is None:
        # Defensive: a verifiable outcome always carries a resolved Candidate.
        return CandidateIdentityVerificationResult(
            response=_response(CandidateIdentityVerificationOutcome.MISMATCH),
            invitation=validation,
        )

    matched = _registered_identifiers_match(candidate, submitted)

    return CandidateIdentityVerificationResult(
        response=_response(
            CandidateIdentityVerificationOutcome.VERIFIED
            if matched
            else CandidateIdentityVerificationOutcome.MISMATCH
        ),
        invitation=validation,
    )
