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

PRD rules enforced here
-----------------------
* FR-12 (page 7): the candidate must re-enter every contact identifier HR
  registered, email is compared without regard to letter case, the link alone
  does not prove identity, and the error must not say which field was wrong.
* Section 5.2 step 3 (page 4) and DD-04 (page 16): if both email and phone were
  registered, both must match.
* Section 9 (page 12): an incorrect identity yields one generic no-match result,
  and an invalid link looks the same whether or not a candidate exists.
* NFR-08 (page 13): no raw token, digest, or contact value is logged or echoed.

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

    Rules, in the order the PRD states them:

    * Every identifier registered on the Candidate must be present in the
      submission and must match (FR-12, DD-04). A missing or wrong identifier
      fails identically, so the caller cannot learn which one was wrong.
    * A Candidate with no registered identifier cannot be verified at all.
    * An anonymized Candidate is never verifiable, even if stale identifiers
      survive on the row. Retention clears the contacts, so this is belt and
      braces, and it fails with the same generic outcome.

    An identifier the Candidate does *not* have registered is ignored rather than
    rejected. FR-12 requires all registered identifiers to match; it says nothing
    about extras, and failing on them would lock out a candidate who typed a new
    phone number while their registered email was correct. Extras cannot help an
    attacker, because every registered identifier still has to match.
    """

    if is_anonymized_candidate(candidate):
        return False

    registered_email = normalize_email(candidate.email)
    phone_registered, registered_phone = _registered_phone(candidate)

    if registered_email is None and not phone_registered:
        return False

    if registered_email is not None:
        if submitted.email is None or submitted.email != registered_email:
            return False

    if phone_registered:
        if registered_phone is None:
            return False
        if submitted.phone is None or submitted.phone != registered_phone:
            return False

    return True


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
