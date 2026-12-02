"""Focused tests for the Issue #93 candidate recording-consent schemas.

These tests cover the contract only: the affirmative-only decision, the
invitation context, timestamp behaviour, response privacy, and token secrecy
through the HTTP validation layer. No database, no invitation lookup, and no
persistence is exercised here, because the schema does none of those things.

The PRD rules under test are section 5.2 step 4 (page 4), FR-15 (page 7),
section 9 (page 12), section 11.3 items 4 and 5 (page 13), FR-16 (page 8),
NFR-08 (page 13), NFR-10 (page 13), and DD-15 (page 18).
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.schemas.candidate_consent import (
    MAX_TOKEN_LENGTH,
    MIN_TOKEN_LENGTH,
    CandidateConsentInputError,
    CandidateConsentSubmissionRequest,
    CandidateConsentSubmissionResponse,
    validate_consent_submission,
)

# A realistic issued token: 32 random bytes as URL-safe Base64, 43 characters.
TOKEN = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0UvW"

# The PRD's display timezone (DD-18, page 18), used to prove the contract keeps
# the offset it is given instead of silently normalizing to UTC.
TEHRAN = timezone(timedelta(hours=3, minutes=30))


def request_data(**overrides) -> dict:
    data = {"token": TOKEN, "accepted": True}
    data.update(overrides)
    return data


def build(**overrides) -> CandidateConsentSubmissionRequest:
    return CandidateConsentSubmissionRequest(**request_data(**overrides))


def response_data(**overrides) -> dict:
    data = {"accepted": True, "accepted_at": datetime(2026, 12, 2, 9, 15, tzinfo=TEHRAN)}
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# 1. Valid affirmative consent
# ---------------------------------------------------------------------------


def test_affirmative_consent_is_accepted() -> None:
    """FR-15: acceptance is the one decision that reaches the backend."""

    request = build()

    assert request.accepted is True
    assert request.token == TOKEN


def test_affirmative_consent_token_is_returned_unchanged() -> None:
    """The token must survive for hashing exactly as issued."""

    request = build()

    assert validate_consent_submission(request) == TOKEN


def test_request_accepts_only_the_two_documented_fields() -> None:
    """Issue #93: invitation context plus the decision, and nothing else."""

    assert set(CandidateConsentSubmissionRequest.model_fields) == {"token", "accepted"}


def test_accepted_field_is_required() -> None:
    """An empty POST is not an affirmative act."""

    with pytest.raises(ValidationError) as error:
        CandidateConsentSubmissionRequest(token=TOKEN)

    assert error.value.errors()[0]["type"] == "missing"


# ---------------------------------------------------------------------------
# 2. Rejection is not representable
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rejected_value",
    [False, 0, "false", "False", "no", "decline", "rejected", None],
)
def test_rejected_decision_is_not_representable(rejected_value: object) -> None:
    """FR-15 and section 9: rejection is frontend-only and cannot be submitted."""

    with pytest.raises(ValidationError):
        build(accepted=rejected_value)


@pytest.mark.parametrize(
    "truthy_stand_in",
    [1, "true", "True", "yes", "on", "1", 1.0, [True], {"accepted": True}],
)
def test_non_boolean_truthy_values_are_not_a_consent_decision(
    truthy_stand_in: object,
) -> None:
    """A consent decision is not a coercion target: only the boolean true counts."""

    with pytest.raises(ValidationError):
        build(accepted=truthy_stand_in)


def test_accepted_field_has_no_negative_literal() -> None:
    """The type itself must not offer a negative decision to submit."""

    annotation = CandidateConsentSubmissionRequest.model_fields["accepted"].annotation

    assert "Literal" in str(annotation)
    assert "False" not in str(annotation)


def test_request_has_no_decision_enum_or_rejection_field() -> None:
    """A boolean-or-enum decision would make rejection representable."""

    fields = set(CandidateConsentSubmissionRequest.model_fields)

    for forbidden in (
        "decision",
        "consent",
        "rejected",
        "declined",
        "accepted_recording",
        "consent_given",
    ):
        assert forbidden not in fields


# ---------------------------------------------------------------------------
# 3. One consent covers both recording sources
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "separate_source_field",
    [
        "webcam",
        "camera",
        "screen",
        "screen_share",
        "screenshare",
        "webcam_consent",
        "screen_consent",
        "recording_sources",
    ],
)
def test_separate_recording_source_fields_are_rejected(
    separate_source_field: str,
) -> None:
    """Issue #93 and section 11.3 item 5: one acceptance covers both sources."""

    with pytest.raises(ValidationError) as error:
        build(**{separate_source_field: True})

    assert error.value.errors()[0]["type"] == "extra_forbidden"


# ---------------------------------------------------------------------------
# 4. Missing or malformed invitation context
# ---------------------------------------------------------------------------


def test_missing_token_is_rejected() -> None:
    with pytest.raises(ValidationError) as error:
        CandidateConsentSubmissionRequest(accepted=True)

    assert error.value.errors()[0]["type"] == "missing"


@pytest.mark.parametrize("blank", ["", "   ", "\t\n", " " * MIN_TOKEN_LENGTH])
def test_blank_token_is_rejected(blank: str) -> None:
    request = build(token=blank)

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_short_token_is_rejected() -> None:
    request = build(token="abc123")

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_over_long_token_is_rejected() -> None:
    request = build(token="a" * (MAX_TOKEN_LENGTH + 1))

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_token_with_illegal_characters_is_rejected() -> None:
    """A token outside the URL-safe Base64 alphabet is malformed, not unknown."""

    request = build(token="A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW")

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_token_with_url_unsafe_characters_is_rejected() -> None:
    request = build(token="A1b2C3d4E5f6G7h8I9j0/K1l2M3n4O5p6Q7r8S9t0UvW+")

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_token_with_surrounding_whitespace_is_rejected_not_trimmed() -> None:
    """The issued token must be hashed exactly as received."""

    request = build(token=f" {TOKEN} ")

    with pytest.raises(CandidateConsentInputError, match="Invalid invitation token"):
        validate_consent_submission(request)


def test_non_string_token_is_rejected_without_echoing_it() -> None:
    """SkipValidation lets a non-string through construction; the guard refuses it."""

    secret = {"private": "do-not-echo-this"}
    request = build(token=secret)

    with pytest.raises(CandidateConsentInputError) as error:
        validate_consent_submission(request)

    assert "do-not-echo-this" not in str(error.value)


@pytest.mark.parametrize(
    "candidate_identifier",
    [
        {"candidate_id": 42},
        {"candidate_code": "CAND-123"},
        {"exam_id": 7},
        {"invitation_id": 9},
        {"exam_invitation_id": 9},
        {"first_name": "Sara"},
        {"last_name": "Ahmadi"},
        {"email": "sara@example.com"},
        {"phone": "+989121234567"},
        {"unexpected_field": "x"},
    ],
)
def test_unexpected_fields_are_rejected(candidate_identifier: dict) -> None:
    """Neither a Candidate id nor a candidate_code is an authentication factor."""

    with pytest.raises(ValidationError) as error:
        build(**candidate_identifier)

    assert error.value.errors()[0]["type"] == "extra_forbidden"


# ---------------------------------------------------------------------------
# 5. No consent wording, version, or content identifier
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "consent_content_field",
    [
        "consent_text",
        "consent_version",
        "consent_text_version",
        "text_version",
        "version",
        "consent_content_id",
        "content_id",
        "consent_id",
        "consent_wording",
    ],
)
def test_consent_content_fields_are_rejected(consent_content_field: str) -> None:
    """Issue #93: the wording, its version, and content ids are not in the contract."""

    with pytest.raises(ValidationError) as error:
        build(**{consent_content_field: "v1"})

    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_request_has_no_consent_content_field() -> None:
    fields = set(CandidateConsentSubmissionRequest.model_fields)

    for forbidden in ("text", "version", "content_id", "wording"):
        assert forbidden not in fields


# ---------------------------------------------------------------------------
# 6. Response: confirmation plus a server timestamp
# ---------------------------------------------------------------------------


def test_response_confirms_acceptance_and_carries_the_timestamp() -> None:
    accepted_at = datetime(2026, 12, 2, 9, 15, tzinfo=TEHRAN)

    response = CandidateConsentSubmissionResponse(
        accepted=True, accepted_at=accepted_at
    )

    assert response.accepted is True
    assert response.accepted_at == accepted_at


def test_response_has_exactly_two_fields() -> None:
    """Issue #93 asks for confirmation and the timestamp, and nothing more."""

    assert set(CandidateConsentSubmissionResponse.model_fields) == {
        "accepted",
        "accepted_at",
    }


def test_response_rejects_a_negative_confirmation() -> None:
    with pytest.raises(ValidationError):
        CandidateConsentSubmissionResponse(**response_data(accepted=False))


def test_response_requires_the_timestamp() -> None:
    with pytest.raises(ValidationError) as error:
        CandidateConsentSubmissionResponse(accepted=True)

    assert error.value.errors()[0]["type"] == "missing"


def test_response_serializes_to_confirmation_and_timestamp_only() -> None:
    response = CandidateConsentSubmissionResponse(**response_data())

    assert json.loads(response.model_dump_json()) == {
        "accepted": True,
        "accepted_at": "2026-12-02T09:15:00+03:30",
    }


# ---------------------------------------------------------------------------
# 7. Timezone-aware timestamp behaviour
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "offset",
    [
        timezone.utc,
        timezone(timedelta(hours=3, minutes=30)),
        timezone(timedelta(hours=-5)),
        timezone(timedelta(hours=5, minutes=45)),
    ],
)
def test_timezone_aware_timestamp_is_accepted_and_keeps_its_offset(
    offset: timezone,
) -> None:
    """The server's instant is preserved; no offset is guessed or rewritten."""

    accepted_at = datetime(2026, 12, 2, 9, 15, tzinfo=offset)

    response = CandidateConsentSubmissionResponse(
        accepted=True, accepted_at=accepted_at
    )

    assert response.accepted_at.utcoffset() == accepted_at.utcoffset()


def test_naive_timestamp_is_rejected() -> None:
    """A naive instant would leave the offset to whoever reads it."""

    with pytest.raises(ValidationError, match="timezone-aware"):
        CandidateConsentSubmissionResponse(
            accepted=True, accepted_at=datetime(2026, 12, 2, 9, 15)
        )


def test_naive_timestamp_from_iso_string_is_rejected() -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        CandidateConsentSubmissionResponse(
            accepted=True, accepted_at="2026-12-02T09:15:00"
        )


def test_timestamp_from_iso_string_with_offset_is_accepted() -> None:
    response = CandidateConsentSubmissionResponse(
        accepted=True, accepted_at="2026-12-02T09:15:00+03:30"
    )

    assert response.accepted_at.utcoffset() == timedelta(hours=3, minutes=30)


def test_timestamp_is_not_defaulted_by_the_schema() -> None:
    """FR-15 and section 9 make the server the authority; the type must not invent one."""

    field = CandidateConsentSubmissionResponse.model_fields["accepted_at"]

    assert field.is_required()


# ---------------------------------------------------------------------------
# 8. Response privacy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "leaked_field",
    [
        {"candidate_id": 42},
        {"candidate_code": "CAND-123"},
        {"token": TOKEN},
        {"email": "sara@example.com"},
        {"phone": "+989121234567"},
        {"exam_id": 7},
        {"invitation_id": 9},
        {"consent_id": 3},
        {"exam_invitation_id": 9},
        {"consent_text": "I agree"},
        {"consent_version": "v1"},
        {"consent_content_id": "c1"},
        {"score": 18},
        {"questions": []},
    ],
)
def test_response_rejects_any_additional_field(leaked_field: dict) -> None:
    """A future caller cannot smuggle identifiers or consent content into the body."""

    with pytest.raises(ValidationError) as error:
        CandidateConsentSubmissionResponse(**response_data(**leaked_field))

    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_response_contains_no_private_data() -> None:
    payload = CandidateConsentSubmissionResponse(**response_data()).model_dump_json()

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
        "version",
        "consent_text",
        "content_id",
    ):
        assert forbidden not in payload.lower()


# ---------------------------------------------------------------------------
# Token secrecy through the HTTP validation layer
# ---------------------------------------------------------------------------


def test_validation_error_body_never_echoes_the_token() -> None:
    """Token-shape failures are handled outside Pydantic's 422 machinery."""

    probe = FastAPI()

    @probe.post("/consent")
    def submit(
        request: CandidateConsentSubmissionRequest,
    ) -> CandidateConsentSubmissionResponse:
        try:
            validate_consent_submission(request)
        except CandidateConsentInputError as error:
            raise HTTPException(
                status_code=400,
                detail="Invalid consent submission",
            ) from error
        return CandidateConsentSubmissionResponse(
            accepted=True, accepted_at=datetime.now(timezone.utc)
        )

    client = TestClient(probe)

    valid = client.post("/consent", json={"token": TOKEN, "accepted": True})
    assert valid.status_code == 200
    assert valid.json()["accepted"] is True

    secret_tokens = [
        "short",
        "A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW",
        "a" * (MAX_TOKEN_LENGTH + 1),
        f" {TOKEN} ",
    ]
    for secret in secret_tokens:
        response = client.post("/consent", json={"token": secret, "accepted": True})
        assert response.status_code == 400
        assert secret not in response.text
        assert "Invalid consent submission" in response.text

    # SkipValidation also prevents a non-string token value from being echoed.
    non_string_secret = {"private": "do-not-echo-this"}
    response = client.post(
        "/consent", json={"token": non_string_secret, "accepted": True}
    )
    assert response.status_code == 400
    assert "do-not-echo-this" not in response.text

    # A rejected decision is refused by the type, before any handler runs.
    rejected = client.post("/consent", json={"token": TOKEN, "accepted": False})
    assert rejected.status_code == 422
    assert TOKEN not in rejected.text

    # Missing token has no token value to disclose; unknown fields stay forbidden.
    missing = client.post("/consent", json={"accepted": True})
    assert missing.status_code == 422
    extra = client.post(
        "/consent",
        json={"token": TOKEN, "accepted": True, "consent_version": "v1"},
    )
    assert extra.status_code == 422
    assert TOKEN not in extra.text


def test_input_error_message_is_static_and_non_revealing() -> None:
    """Every rejection message is fixed text with no input echoed."""

    cases = [
        build(token=""),
        build(token="abc123"),
        build(token="a" * (MAX_TOKEN_LENGTH + 1)),
        build(token="A1b2C3d4E5f6G7h8I9j0 K1l2M3n4O5p6Q7r8S9t0UvW"),
    ]

    for request in cases:
        with pytest.raises(CandidateConsentInputError) as error:
            validate_consent_submission(request)
        message = str(error.value)
        assert message == "Invalid invitation token"
        assert TOKEN not in message
        assert "sara@example.com" not in message


def test_token_shape_rule_is_not_a_pydantic_validator() -> None:
    """The cross-field guard must stay outside Pydantic or it echoes the token."""

    request = build(token="short")

    # Construction succeeds; the rule is applied explicitly by the caller.
    assert request.token == "short"
    with pytest.raises(CandidateConsentInputError):
        validate_consent_submission(request)


# ---------------------------------------------------------------------------
# 9. Package exports
# ---------------------------------------------------------------------------


def test_schema_package_exports_the_consent_contract() -> None:
    """Issue #93: the contract is available from the existing schema package."""

    from app.schemas import (
        CandidateConsentInputError as ExportedError,
        CandidateConsentSubmissionRequest as ExportedRequest,
        CandidateConsentSubmissionResponse as ExportedResponse,
        validate_consent_submission as exported_validate,
    )

    assert ExportedRequest is CandidateConsentSubmissionRequest
    assert ExportedResponse is CandidateConsentSubmissionResponse
    assert ExportedError is CandidateConsentInputError
    assert exported_validate is validate_consent_submission


def test_consent_exports_are_listed_in_dunder_all() -> None:
    import app.schemas as package

    for name in (
        "CandidateConsentInputError",
        "CandidateConsentSubmissionRequest",
        "CandidateConsentSubmissionResponse",
        "validate_consent_submission",
    ):
        assert name in package.__all__
        assert hasattr(package, name)


def test_identity_verification_exports_still_work() -> None:
    """Adding the consent contract must not disturb the Issue #87 exports."""

    from app.schemas import (
        CandidateIdentityVerificationRequest,
        CandidateIdentityVerificationResponse,
        normalize_identity_contact,
    )

    assert CandidateIdentityVerificationRequest is not None
    assert CandidateIdentityVerificationResponse is not None
    assert callable(normalize_identity_contact)
