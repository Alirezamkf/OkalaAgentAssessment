"""Focused tests for the Issue #109 candidate assessment-start schemas.

These tests cover the contract only: the token-only request, the two successful
outcomes, the authoritative server clock, response privacy, and token secrecy
through the HTTP validation layer. No database, no invitation lookup, no attempt
creation, and no state transition is exercised here, because the schema does none
of those things.

The PRD rules under test are section 5.2 (page 4), section 5.3 (page 5), section
6.2 (page 5), FR-10 (page 7), FR-13 (page 7), FR-16 (page 8), FR-17 (page 8),
section 9 (page 12), NFR-08 (page 13), and NFR-10 (page 13).
"""

import json
from datetime import datetime, timedelta, timezone

import pytest
from uuid import UUID
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.models.assessment_attempt import AttemptStatus
from app.schemas.candidate_assessment_start import (
    MAX_TOKEN_LENGTH,
    MIN_TOKEN_LENGTH,
    CandidateAssessmentStartInputError,
    CandidateAssessmentStartOutcome,
    CandidateAssessmentStartRequest,
    CandidateAssessmentStartResponse,
    validate_assessment_start_request,
)

# A realistic issued token: 32 random bytes as URL-safe Base64, 43 characters.
TOKEN = "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0UvW"

# The PRD's display timezone (DD-18, page 18), used to prove the contract keeps
# the offset it is given instead of silently normalizing to UTC.
TEHRAN = timezone(timedelta(hours=3, minutes=30))

STARTED_AT = datetime(2026, 12, 3, 9, 0, tzinfo=TEHRAN)
DEADLINE_AT = STARTED_AT + timedelta(minutes=25)


def request_data(**overrides) -> dict:
    data = {"token": TOKEN, "session_id": UUID("00000000-0000-0000-0000-000000000001"), "session_generation": 1}
    data.update(overrides)
    return data


def build(**overrides) -> CandidateAssessmentStartRequest:
    return CandidateAssessmentStartRequest(**request_data(**overrides))


def response_data(**overrides) -> dict:
    data = {
        "outcome": CandidateAssessmentStartOutcome.STARTED,
        "attempt_id": 17,
        "status": AttemptStatus.IN_PROGRESS,
        "started_at": STARTED_AT,
        "deadline_at": DEADLINE_AT,
    }
    data.update(overrides)
    return data


def build_response(**overrides) -> CandidateAssessmentStartResponse:
    return CandidateAssessmentStartResponse(**response_data(**overrides))


# ---------------------------------------------------------------------------
# 1. The request is the token and nothing else
# ---------------------------------------------------------------------------


def test_token_only_request_is_accepted() -> None:
    """Section 5.2: the invitation token is the candidate's only credential."""

    request = build()

    assert request.token == TOKEN


def test_request_declares_exactly_one_field() -> None:
    """Issue #109: no candidate id, exam id, flag, or timestamp is in the contract."""

    assert set(CandidateAssessmentStartRequest.model_fields) == {"token", "session_id", "session_generation"}


def test_token_is_returned_unchanged_for_hashing() -> None:
    """The token must survive for hashing exactly as issued."""

    assert validate_assessment_start_request(build()) == TOKEN


def test_missing_token_is_rejected() -> None:
    with pytest.raises(ValidationError) as error:
        CandidateAssessmentStartRequest()

    assert error.value.errors()[0]["type"] == "missing"
    assert error.value.errors()[0]["loc"] == ("token",)


@pytest.mark.parametrize(
    "injected_field",
    [
        {"candidate_id": 42},
        {"candidate_code": "CAND-123"},
        {"exam_id": 7},
        {"invitation_id": 9},
        {"exam_invitation_id": 9},
        {"attempt_id": 3},
        {"first_name": "Sara"},
        {"last_name": "Ahmadi"},
        {"email": "sara@example.com"},
        {"phone": "+989121234567"},
        {"unexpected_field": "x"},
    ],
)
def test_identity_and_identifier_injection_is_rejected(injected_field: dict) -> None:
    """Neither a Candidate id nor a candidate_code is an authentication factor."""

    with pytest.raises(ValidationError) as error:
        build(**injected_field)

    assert error.value.errors()[0]["type"] == "extra_forbidden"


@pytest.mark.parametrize(
    "client_assertion",
    [
        {"identity_verified": True},
        {"identity_verified_at": "2026-12-03T09:00:00+03:30"},
        {"consent_accepted": True},
        {"consent_given": True},
        {"consent_version": 1},
        {"consent_text_version": 1},
        {"camera_ready": True},
        {"screen_share_ready": True},
        {"equipment_ready": True},
        {"ready": True},
        {"preflight_complete": True},
        {"started_at": "2026-12-03T09:00:00+03:30"},
        {"deadline_at": "2026-12-03T09:25:00+03:30"},
        {"attempt_status": "In Progress"},
        {"status": "In Progress"},
    ],
)
def test_client_supplied_readiness_flags_are_rejected(client_assertion: dict) -> None:
    """FR-16: readiness is a server-side conclusion, never a client claim."""

    with pytest.raises(ValidationError) as error:
        build(**client_assertion)

    assert error.value.errors()[0]["type"] == "extra_forbidden"


def test_request_has_no_readiness_or_timestamp_field() -> None:
    """A field the contract does not declare cannot be asserted by a caller."""

    fields = set(CandidateAssessmentStartRequest.model_fields)

    for forbidden in (
        "candidate_id",
        "candidate_code",
        "exam_id",
        "invitation_id",
        "identity_verified",
        "consent_accepted",
        "ready",
        "started_at",
        "deadline_at",
        "status",
    ):
        assert forbidden not in fields


# ---------------------------------------------------------------------------
# 2. Token shape: malformed is refused, and never echoed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "malformed",
    [
        "",
        "short",
        "a" * (MIN_TOKEN_LENGTH - 1),
        "a" * (MAX_TOKEN_LENGTH + 1),
        "has spaces in it and is long enough",
        "has+plus/and=paddingAAAAAAAAAAAAAAAAA",
        "unicode-ü-token-value-long-enough",
        "\n" + "a" * 40,
        "a" * 40 + "\n",
    ],
)
def test_malformed_token_values_are_refused(malformed: str) -> None:
    """Anything outside the issued alphabet is malformed, not merely unknown."""

    with pytest.raises(CandidateAssessmentStartInputError, match="Invalid invitation token"):
        validate_assessment_start_request(build(token=malformed))


def test_token_is_never_trimmed_before_hashing() -> None:
    """A padded token must fail rather than be quietly repaired."""

    with pytest.raises(CandidateAssessmentStartInputError):
        validate_assessment_start_request(build(token=f" {TOKEN} "))


@pytest.mark.parametrize(
    "non_string",
    [12345, None, True, 3.5, ["a" * 43], {"token": "a" * 43}],
)
def test_non_string_tokens_are_refused_without_echoing_them(non_string: object) -> None:
    """SkipValidation lets a non-string through construction; the guard refuses it."""

    with pytest.raises(CandidateAssessmentStartInputError) as error:
        validate_assessment_start_request(build(token=non_string))

    assert "Invalid invitation token" in str(error.value)


def test_non_string_token_error_does_not_contain_the_value() -> None:
    secret = {"private": "do-not-echo-this"}

    with pytest.raises(CandidateAssessmentStartInputError) as error:
        validate_assessment_start_request(build(token=secret))

    assert "do-not-echo-this" not in str(error.value)


def test_token_is_absent_from_the_model_repr() -> None:
    """NFR-08: a logged model must not carry the bearer credential.

    The repr now renders the two session-ownership fields, because they are part
    of the request contract. The credential is still the one field dropped, so
    the exact repr is asserted rather than a substring check: it proves the token
    is absent *and* that nothing else went missing with it.
    """

    request = build()

    assert TOKEN not in repr(request)
    assert TOKEN not in str(request)
    assert repr(request) == (
        "CandidateAssessmentStartRequest("
        "session_id=UUID('00000000-0000-0000-0000-000000000001'), "
        "session_generation=1)"
    )


def test_token_is_absent_from_validation_errors() -> None:
    """An unexpected field must not drag the token into the error text."""

    with pytest.raises(ValidationError) as error:
        build(candidate_id=42)

    rendered = str(error.value) + json.dumps(error.value.errors(), default=str)
    assert TOKEN not in rendered


def test_token_is_absent_from_the_http_422_body() -> None:
    """FastAPI serialises ``exc.errors()``; the token must not ride along.

    This is the reason the token uses ``SkipValidation`` with a separate guard
    instead of a model-level validator: a model validator's echoed input is the
    whole request body.

    The body here carries the session fields as well as the smuggled
    ``candidate_id``. That matters: a body missing a *required* field makes
    Pydantic report ``input`` as the whole submitted object, which would echo the
    token for a reason that has nothing to do with the token field. Supplying the
    session fields reaches the extra-field path this test is about, where the
    only echoed input is the smuggled value itself.
    """

    app = FastAPI()

    @app.post("/start")
    def start(request: CandidateAssessmentStartRequest) -> dict:
        return {"ok": True}

    client = TestClient(app)

    response = client.post(
        "/start",
        json={
            "token": TOKEN,
            "session_id": "00000000-0000-0000-0000-000000000001",
            "session_generation": 1,
            "candidate_id": 42,
        },
    )

    assert response.status_code == 422
    # The refusal is the smuggled field, not a missing one: this is the path
    # under test, and the one whose error body must stay token-free.
    assert [error["loc"] for error in response.json()["detail"]] == [
        ["body", "candidate_id"]
    ]
    assert TOKEN not in response.text


def test_token_is_absent_from_the_http_400_body() -> None:
    """A malformed token is refused with a fixed message and no echo."""

    app = FastAPI()

    @app.post("/start")
    def start(request: CandidateAssessmentStartRequest) -> dict:
        try:
            validate_assessment_start_request(request)
        except CandidateAssessmentStartInputError:
            raise HTTPException(status_code=400, detail="Invalid start request") from None
        return {"ok": True}

    client = TestClient(app)
    malformed = "not a valid token value"

    response = client.post(
        "/start",
        json={
            "token": malformed,
            "session_id": "00000000-0000-0000-0000-000000000001",
            "session_generation": 1,
        },
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Invalid start request"}
    assert malformed not in response.text


def test_model_dump_still_carries_the_token_for_the_service() -> None:
    """The repr redaction protects logs, not the one path that has to hash it."""

    assert build().model_dump()["token"] == TOKEN


# ---------------------------------------------------------------------------
# 3. The successful response: a running attempt and its authoritative clock
# ---------------------------------------------------------------------------


def test_started_response_is_valid() -> None:
    response = build_response()

    assert response.outcome is CandidateAssessmentStartOutcome.STARTED
    assert response.status is AttemptStatus.IN_PROGRESS
    assert response.attempt_id == 17


def test_resumed_response_is_valid() -> None:
    """Section 5.3: re-entry reports the same attempt and the same clock."""

    response = build_response(outcome=CandidateAssessmentStartOutcome.RESUMED)

    assert response.outcome is CandidateAssessmentStartOutcome.RESUMED
    assert response.started_at == STARTED_AT
    assert response.deadline_at == DEADLINE_AT


def test_the_two_successful_outcomes_are_the_only_members() -> None:
    assert {member.value for member in CandidateAssessmentStartOutcome} == {
        "Started",
        "Resumed",
    }


def test_response_declares_exactly_the_documented_fields() -> None:
    """No candidate data, no token, no consent version, no question."""

    assert set(CandidateAssessmentStartResponse.model_fields) == {
        "outcome",
        "attempt_id",
        "status",
        "started_at",
        "deadline_at",
    }


def test_response_keeps_the_offset_it_is_given() -> None:
    """The contract must not silently normalize to UTC."""

    response = build_response()

    assert response.started_at.utcoffset() == timedelta(hours=3, minutes=30)
    assert response.deadline_at.utcoffset() == timedelta(hours=3, minutes=30)


def test_response_accepts_utc_timestamps() -> None:
    utc = timezone.utc
    start = datetime(2026, 12, 3, 5, 30, tzinfo=utc)

    response = build_response(started_at=start, deadline_at=start + timedelta(minutes=25))

    assert response.started_at == start


@pytest.mark.parametrize("field", ["started_at", "deadline_at"])
def test_naive_timestamps_are_rejected(field: str) -> None:
    """FR-17: an offset must never be guessed at the boundary."""

    naive = datetime(2026, 12, 3, 9, 0)

    with pytest.raises(ValidationError) as error:
        build_response(**{field: naive})

    assert "timezone-aware" in str(error.value)


def test_deadline_equal_to_the_start_is_rejected() -> None:
    """A zero-length attempt is not a running attempt."""

    with pytest.raises(ValidationError) as error:
        build_response(deadline_at=STARTED_AT)

    assert "deadline_at must be after started_at" in str(error.value)


def test_deadline_before_the_start_is_rejected() -> None:
    with pytest.raises(ValidationError) as error:
        build_response(deadline_at=STARTED_AT - timedelta(minutes=1))

    assert "deadline_at must be after started_at" in str(error.value)


@pytest.mark.parametrize(
    "invalid_identifier",
    [0, -1, -17, True, False, "17", 3.5, None],
)
def test_invalid_attempt_identifiers_are_rejected(invalid_identifier: object) -> None:
    """The attempt id is a real database identifier, not a client-chosen label.

    ``True`` and ``"17"`` are refused rather than coerced, because a boolean or a
    string standing in for a row id is a contract hole, not a convenience.
    """

    with pytest.raises(ValidationError):
        build_response(attempt_id=invalid_identifier)


@pytest.mark.parametrize(
    "invalid_status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
        "Not Started",
        "Submitted",
        "in progress",
        None,
    ],
)
def test_only_in_progress_is_a_representable_status(invalid_status: object) -> None:
    """Section 6.2: every other state is not running, so a start cannot report it."""

    with pytest.raises(ValidationError):
        build_response(status=invalid_status)


def test_the_in_progress_string_is_accepted_as_the_enum_member() -> None:
    """``AttemptStatus`` is a ``str`` enum, so its own value validates to itself.

    This is not a loophole: ``"In Progress"`` *is* the member's value, and the
    field still cannot hold ``"Submitted"`` or any other state.
    """

    response = build_response(status="In Progress")

    assert response.status is AttemptStatus.IN_PROGRESS


def test_invalid_outcome_is_rejected() -> None:
    with pytest.raises(ValidationError):
        build_response(outcome="In Progress")


# ---------------------------------------------------------------------------
# 4. Response privacy
# ---------------------------------------------------------------------------

# Values that must never appear in a serialized start response.
FORBIDDEN_IN_RESPONSE = (
    "token",
    "digest",
    "email",
    "phone",
    "first_name",
    "last_name",
    "candidate_id",
    "candidate_code",
    "exam_id",
    "invitation_id",
    "consent",
    "version",
    "score",
    "official_score",
    "max_score",
    "answer",
    "answer_key",
    "correct",
    "question",
    "option",
    "hr_decision",
    "current_question_position",
    "completed_at",
    "created_at",
)


def test_serialized_response_carries_no_forbidden_field() -> None:
    """FR-13 and Issue #109: no candidate data, key, score, question, or consent."""

    payload = build_response().model_dump(mode="json")

    for forbidden in FORBIDDEN_IN_RESPONSE:
        assert forbidden not in payload


def test_serialized_response_carries_no_contact_value_or_token() -> None:
    payload = json.dumps(build_response().model_dump(mode="json"))

    for secret in (TOKEN, "sara@example.com", "+989121234567", "Ahmadi"):
        assert secret not in payload


def test_serialized_response_exposes_only_the_five_documented_keys() -> None:
    payload = build_response().model_dump(mode="json")

    assert set(payload) == {"outcome", "attempt_id", "status", "started_at", "deadline_at"}


def test_response_does_not_carry_the_first_question() -> None:
    """Question delivery is a separate operation and stays outside Issue #109."""

    fields = set(CandidateAssessmentStartResponse.model_fields)

    for forbidden in ("question", "first_question", "questions", "current_question"):
        assert forbidden not in fields


def test_response_has_no_orm_dump_path() -> None:
    """The contract is built from explicit fields, not from an ORM object.

    ``from_attributes`` is deliberately absent: the response is assembled by the
    future service from the attempt plus the server clock, so no ORM column can
    leak in by being present on the model.
    """

    assert CandidateAssessmentStartResponse.model_config.get("from_attributes") is not True
