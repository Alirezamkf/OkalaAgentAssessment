"""Focused tests for the Issue #87 candidate identity-verification schemas.

These tests cover the contract only: accepted identifier combinations, input
format validation, canonical phone normalization, and response privacy. No
database, no candidate lookup, and no identity comparison is exercised here,
because the schema does none of those things.

Rules under test: at least one contact identifier is required, any one
registered identifier verifies, section 9 (page 12), and NFR-08 (page 13). The
"any one identifier" rule supersedes the stricter reading of FR-12 (page 7),
section 5.2 step 3 (page 4) and DD-04 (page 16).
"""

import json

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.schemas.candidate_identity_verification import (
    MAX_TOKEN_LENGTH,
    CandidateIdentityInputError,
    CandidateIdentityVerificationOutcome,
    CandidateIdentityVerificationRequest,
    CandidateIdentityVerificationResponse,
    NormalizedIdentityContact,
    normalize_identity_contact,
)

# A realistic issued token: 32 random bytes as URL-safe Base64, 43 characters.
TOKEN = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0UvW"


def request_data(**overrides) -> dict:
    data = {"token": TOKEN, "email": "sara@example.com"}
    data.update(overrides)
    return data


def build(**overrides) -> CandidateIdentityVerificationRequest:
    return CandidateIdentityVerificationRequest(**request_data(**overrides))


# ---------------------------------------------------------------------------
# 1. Every PRD-approved identifier combination
# ---------------------------------------------------------------------------


def test_email_only_is_accepted() -> None:
    """FR-12: HR may register email alone, so email alone must verify."""

    request = build(email="sara@example.com", phone=None)
    contact = normalize_identity_contact(request)

    assert contact == NormalizedIdentityContact(
        email="sara@example.com", phone=None
    )


def test_phone_only_is_accepted() -> None:
    """FR-12: HR may register phone alone, so phone alone must verify."""

    request = build(email=None, phone="+989121234567")
    contact = normalize_identity_contact(request)

    assert contact == NormalizedIdentityContact(email=None, phone="+989121234567")


def test_email_and_phone_together_are_accepted() -> None:
    """Both identifiers may be supplied together; both are then compared."""

    request = build(email="sara@example.com", phone="+989121234567")
    contact = normalize_identity_contact(request)

    assert contact == NormalizedIdentityContact(
        email="sara@example.com", phone="+989121234567"
    )


# ---------------------------------------------------------------------------
# 2. Missing required identifiers
# ---------------------------------------------------------------------------


def test_no_contact_identifier_is_rejected() -> None:
    """At least one identifier is required; the schema alone allows none."""

    request = build(email=None, phone=None)

    with pytest.raises(CandidateIdentityInputError) as error:
        normalize_identity_contact(request)

    assert "email or phone" in str(error.value)


def test_missing_identifier_error_does_not_echo_the_token() -> None:
    """The rejection must not leak the bearer token through its message."""

    request = build(email=None, phone=None)

    with pytest.raises(CandidateIdentityInputError) as error:
        normalize_identity_contact(request)

    assert TOKEN not in str(error.value)


def test_phone_region_without_phone_is_rejected() -> None:
    request = build(email="sara@example.com", phone=None, phone_region="IR")

    with pytest.raises(CandidateIdentityInputError) as error:
        normalize_identity_contact(request)

    assert "region requires a phone" in str(error.value)


# ---------------------------------------------------------------------------
# 3. Invalid email formats
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_email",
    ["not-an-email", "sara@", "@example.com", "sara example@test.com", ""],
)
def test_invalid_email_is_rejected(bad_email: str) -> None:
    with pytest.raises(ValidationError):
        build(email=bad_email)


def test_email_is_case_folded_for_comparison() -> None:
    """FR-12: email is compared without regard to letter case."""

    request = build(email="  Sara.Ahmadi@Example.COM  ")
    contact = normalize_identity_contact(request)

    assert contact.email == "sara.ahmadi@example.com"


# ---------------------------------------------------------------------------
# 4-6. Phone formats and normalization
# ---------------------------------------------------------------------------


def test_invalid_phone_is_rejected() -> None:
    request = build(email=None, phone="+9800000000")

    with pytest.raises(CandidateIdentityInputError) as error:
        normalize_identity_contact(request)

    assert "Invalid phone number" in str(error.value)


def test_national_phone_without_region_is_rejected() -> None:
    """No country calling code is guessed for an ambiguous national number."""

    request = build(email=None, phone="09121234567")

    with pytest.raises(CandidateIdentityInputError) as error:
        normalize_identity_contact(request)

    assert "phone region is required" in str(error.value)


def test_national_phone_with_region_normalizes_to_e164() -> None:
    request = build(email=None, phone="09121234567", phone_region="IR")
    contact = normalize_identity_contact(request)

    assert contact.phone == "+989121234567"


def test_international_phone_normalizes_without_region() -> None:
    request = build(email=None, phone="+989121234567")
    contact = normalize_identity_contact(request)

    assert contact.phone == "+989121234567"


def test_national_and_international_forms_are_equivalent() -> None:
    """The two representations must canonicalize to the same stored value."""

    national = normalize_identity_contact(
        build(email=None, phone="09121234567", phone_region="IR")
    )
    international = normalize_identity_contact(
        build(email=None, phone="+989121234567")
    )

    assert national.phone == international.phone


def test_phone_region_is_case_insensitive_and_trimmed() -> None:
    request = build(email=None, phone="09121234567", phone_region=" ir ")
    contact = normalize_identity_contact(request)

    assert request.phone_region == "IR"
    assert contact.phone == "+989121234567"


def test_unsupported_phone_region_is_rejected() -> None:
    with pytest.raises(ValidationError, match="Unsupported phone region"):
        build(email=None, phone="09121234567", phone_region="XX")


def test_malformed_phone_region_is_rejected() -> None:
    with pytest.raises(ValidationError, match="two-letter country code"):
        build(email=None, phone="09121234567", phone_region="IRN")


def test_blank_phone_is_rejected() -> None:
    with pytest.raises(ValidationError):
        build(email="sara@example.com", phone="   ")


# ---------------------------------------------------------------------------
# 7. Blank or malformed invitation tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_token_is_rejected(blank: str) -> None:
    request = build(token=blank)
    with pytest.raises(CandidateIdentityInputError, match="Invalid invitation token"):
        normalize_identity_contact(request)


def test_short_token_is_rejected() -> None:
    request = build(token="abc123")
    with pytest.raises(CandidateIdentityInputError, match="Invalid invitation token"):
        normalize_identity_contact(request)


def test_token_with_illegal_characters_is_rejected() -> None:
    """A token outside the URL-safe Base64 alphabet is malformed, not unknown."""

    request = build(token="A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW")
    with pytest.raises(CandidateIdentityInputError, match="Invalid invitation token"):
        normalize_identity_contact(request)


def test_token_with_url_unsafe_characters_is_rejected() -> None:
    request = build(token="A1b2C3d4E5f6G7h8I9j0/K1l2M3n4O5p6Q7r8S9t0UvW+")
    with pytest.raises(CandidateIdentityInputError, match="Invalid invitation token"):
        normalize_identity_contact(request)


def test_over_long_token_is_rejected() -> None:
    request = build(token="a" * (MAX_TOKEN_LENGTH + 1))
    with pytest.raises(CandidateIdentityInputError, match="Invalid invitation token"):
        normalize_identity_contact(request)


def test_token_is_preserved_verbatim() -> None:
    """A valid opaque token is kept byte-for-byte for digest calculation."""

    request = build()
    assert request.token == TOKEN
    assert normalize_identity_contact(request).email == "sara@example.com"


def test_token_is_required() -> None:
    with pytest.raises(ValidationError):
        CandidateIdentityVerificationRequest(email="sara@example.com")


# ---------------------------------------------------------------------------
# 8. Rejection of unexpected fields, including candidate identifiers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"candidate_id": 42},
        {"candidate_code": "CAND-123"},
        {"exam_id": 7},
        {"invitation_id": 9},
        {"first_name": "Sara"},
        {"last_name": "Ahmadi"},
        {"unexpected_field": "x"},
    ],
)
def test_unexpected_fields_are_rejected(extra: dict) -> None:
    """Neither a Candidate id nor a candidate_code is an authentication factor."""

    with pytest.raises(ValidationError):
        build(**extra)


def test_candidate_identifiers_are_not_part_of_the_contract() -> None:
    fields = set(CandidateIdentityVerificationRequest.model_fields)

    assert fields == {"token", "email", "phone", "phone_region"}
    assert "candidate_id" not in fields
    assert "candidate_code" not in fields


# ---------------------------------------------------------------------------
# 9. Response privacy
# ---------------------------------------------------------------------------


def test_response_has_exactly_one_field() -> None:
    """The response type leaves nowhere to put a leaked detail.

    The only addition is ``retry_after_seconds``, which exists so the Frontend
    can count down an active lockout from the server's own figure.
    """

    assert set(CandidateIdentityVerificationResponse.model_fields) == {
        "outcome",
        "retry_after_seconds",
    }


def test_response_rejects_any_additional_field() -> None:
    """A future caller cannot smuggle contact details or a token into the body."""

    for extra in (
        {"candidate_id": 42},
        {"candidate_code": "CAND-123"},
        {"token": TOKEN},
        {"email": "sara@example.com"},
        {"phone": "+989121234567"},
        {"exam_id": 7},
        {"invitation_id": 9},
        {"score": 18},
        {"questions": []},
        {"answer_key": "A"},
    ):
        with pytest.raises(ValidationError):
            CandidateIdentityVerificationResponse(
                outcome=CandidateIdentityVerificationOutcome.VERIFIED, **extra
            )


def test_success_response_contains_no_private_data() -> None:
    response = CandidateIdentityVerificationResponse(
        outcome=CandidateIdentityVerificationOutcome.VERIFIED
    )
    payload = response.model_dump_json()

    assert json.loads(payload) == {"outcome": "Verified", "retry_after_seconds": None}
    for forbidden in (
        "candidate",
        "token",
        "email",
        "phone",
        "score",
        "question",
        "answer",
        "exam",
        "invitation",
    ):
        assert forbidden not in payload.lower()


# ---------------------------------------------------------------------------
# 10. No field-specific mismatch information
# ---------------------------------------------------------------------------


def test_outcome_has_no_field_specific_member() -> None:
    """FR-12: the message must not say which field was wrong."""

    members = {member.name for member in CandidateIdentityVerificationOutcome}

    assert members == {"VERIFIED", "MISMATCH", "LOCKED"}
    for forbidden in ("EMAIL", "PHONE", "CONTACT", "NOT_FOUND", "UNKNOWN"):
        assert not any(forbidden in member for member in members)


def test_mismatch_outcome_is_a_single_generic_value() -> None:
    response = CandidateIdentityVerificationResponse(
        outcome=CandidateIdentityVerificationOutcome.MISMATCH
    )

    assert response.model_dump() == {"outcome": "Mismatch", "retry_after_seconds": None}


def test_locked_outcome_carries_only_the_remaining_duration() -> None:
    response = CandidateIdentityVerificationResponse(
        outcome=CandidateIdentityVerificationOutcome.LOCKED,
        retry_after_seconds=840,
    )

    assert response.model_dump() == {
        "outcome": "Locked",
        "retry_after_seconds": 840,
    }


# ---------------------------------------------------------------------------
# Token secrecy through the HTTP validation layer
# ---------------------------------------------------------------------------


def test_validation_error_body_never_echoes_the_token() -> None:
    """Token-shape failures are handled outside Pydantic's 422 machinery."""

    probe = FastAPI()

    @probe.post("/verify")
    def verify(
        request: CandidateIdentityVerificationRequest,
    ) -> CandidateIdentityVerificationResponse:
        try:
            normalize_identity_contact(request)
        except CandidateIdentityInputError as error:
            raise HTTPException(
                status_code=400,
                detail="Invalid identity verification input",
            ) from error
        return CandidateIdentityVerificationResponse(
            outcome=CandidateIdentityVerificationOutcome.VERIFIED
        )

    client = TestClient(probe)

    valid = client.post(
        "/verify", json={"token": TOKEN, "email": "sara@example.com"}
    )
    assert valid.status_code == 200

    secret_tokens = [
        "short",
        "A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW",
        "a" * (MAX_TOKEN_LENGTH + 1),
    ]
    for secret in secret_tokens:
        response = client.post(
            "/verify", json={"token": secret, "email": "sara@example.com"}
        )
        assert response.status_code == 400
        assert secret not in response.text
        assert "Invalid identity verification input" in response.text

    # SkipValidation also prevents a non-string token value from being echoed.
    non_string_secret = {"private": "do-not-echo-this"}
    response = client.post(
        "/verify",
        json={"token": non_string_secret, "email": "sara@example.com"},
    )
    assert response.status_code == 400
    assert "do-not-echo-this" not in response.text

    # Missing token has no token value to disclose; unknown fields remain forbidden.
    missing = client.post("/verify", json={"email": "sara@example.com"})
    assert missing.status_code == 422
    extra = client.post(
        "/verify",
        json={"token": TOKEN, "email": "sara@example.com", "candidate_id": 42},
    )
    assert extra.status_code == 422
    assert TOKEN not in extra.text


def test_missing_identifier_raises_a_domain_error_not_a_validation_error() -> None:
    """The cross-field rule must not be a Pydantic validator on this schema."""

    request = build(email=None, phone=None)

    # Construction succeeds; the rule is applied explicitly by the caller.
    assert request.email is None and request.phone is None
    with pytest.raises(CandidateIdentityInputError):
        normalize_identity_contact(request)


def test_input_error_message_is_static_and_non_revealing() -> None:
    """Every rejection message is fixed text with no input echoed."""

    cases = [
        build(email=None, phone=None),
        build(email="sara@example.com", phone=None, phone_region="IR"),
        build(email=None, phone="09121234567"),
        build(email=None, phone="+9800000000"),
    ]

    for request in cases:
        with pytest.raises(CandidateIdentityInputError) as error:
            normalize_identity_contact(request)
        message = str(error.value)
        assert TOKEN not in message
        assert "sara@example.com" not in message
        assert "09121234567" not in message
