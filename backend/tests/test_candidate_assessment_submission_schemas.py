"""Focused tests for the Issue #132 candidate assessment-submission schemas.

These tests cover the contract only: the empty request body and its refusal of
every client-supplied field, the single permitted response status, the
timezone rule on the server timestamp, the non-negative unanswered-question
count, and the privacy of the serialized response. No database, no invitation
lookup, no attempt lookup, no status transition, no answer locking, and no
scoring is exercised here, because the schema does none of those things.

The rules under test are FR-22 of the approved PRD (page 8) together with the
attempt-status table in section 6.2 (page 5), the terminal-state rule in section
5.3 (page 5), the error-behaviour table in section 9 (page 12), and delivery item
9 (page 14), plus the conventions the merged candidate contracts establish.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.models.assessment_attempt import AttemptStatus
from app.schemas.candidate_assessment_submission import (
    CandidateAssessmentSubmissionRequest,
    CandidateAssessmentSubmissionResponse,
)

# The PRD's display timezone (DD-18, page 18), used to prove the contract keeps
# the offset it is given instead of silently normalizing to UTC.
TEHRAN = timezone(timedelta(hours=3, minutes=30))

SUBMITTED_AT = datetime(2026, 12, 5, 12, 30, tzinfo=TEHRAN)

# A submission in which the candidate answered every question.
NO_UNANSWERED = 0

# A submission in which the candidate left questions behind, which FR-22 requires
# the server to announce and which does not prevent the submission.
SOME_UNANSWERED = 4


def response_data(**overrides) -> dict:
    data = {
        "status": AttemptStatus.SUBMITTED,
        "submitted_at": SUBMITTED_AT,
        "unanswered_question_count": NO_UNANSWERED,
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# 1. The request body is empty, and that is the whole request
# ---------------------------------------------------------------------------


def test_an_empty_request_body_is_valid():
    request = CandidateAssessmentSubmissionRequest()

    assert request.model_dump() == {}


def test_the_request_declares_no_fields():
    """The submission has nothing for the candidate to state."""

    assert CandidateAssessmentSubmissionRequest.model_fields == {}


def test_the_request_is_constructible_from_an_empty_mapping():
    request = CandidateAssessmentSubmissionRequest(**{})

    assert request.model_dump() == {}


# ---------------------------------------------------------------------------
# 2. Every client-supplied field is refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value",
    [
        ("attempt_id", 42),
        ("candidate_id", 7),
        ("exam_id", 3),
        ("exam_invitation_id", 11),
        ("token", "a" * 43),
        ("status", "Submitted"),
        ("attempt_status", "Submitted"),
        ("submitted_at", "2026-12-05T12:30:00+03:30"),
        ("completed_at", "2026-12-05T12:30:00+03:30"),
        ("unanswered_question_count", 4),
        ("official_score", 18),
        ("max_score", 20),
        ("hr_decision", "Accepted"),
        ("hr_notes", "internal"),
    ],
)
def test_client_supplied_fields_are_refused(field, value):
    """The backend owns the attempt, its status, and the submission instant."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionRequest(**{field: value})


# ---------------------------------------------------------------------------
# 3. The response accepts only the Submitted status
# ---------------------------------------------------------------------------


def test_a_submitted_response_is_valid():
    response = CandidateAssessmentSubmissionResponse(**response_data())

    assert response.status is AttemptStatus.SUBMITTED
    assert response.submitted_at == SUBMITTED_AT
    assert response.unanswered_question_count == NO_UNANSWERED


def test_the_status_accepts_the_exact_enum_value_string():
    """``AttemptStatus`` is a ``str`` enum, so its own value is the same status."""

    response = CandidateAssessmentSubmissionResponse(
        **response_data(status="Submitted")
    )

    assert response.status is AttemptStatus.SUBMITTED


@pytest.mark.parametrize(
    "invalid_status",
    [
        AttemptStatus.NOT_STARTED,
        AttemptStatus.IN_PROGRESS,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
        AttemptStatus.CANCELLED,
    ],
)
def test_every_other_attempt_status_is_refused(invalid_status):
    """Only the candidate's final submission produces this response."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(status=invalid_status))


@pytest.mark.parametrize(
    "invalid_status",
    ["In Progress", "Timed Out", "Interrupted", "Cancelled", "Not Started"],
)
def test_other_status_value_strings_are_refused(invalid_status):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(status=invalid_status))


@pytest.mark.parametrize("invalid_status", ["submitted", "SUBMITTED", "Submited"])
def test_a_miscased_or_misspelled_status_is_refused(invalid_status):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(status=invalid_status))


def test_a_missing_status_is_refused():
    data = response_data()
    del data["status"]

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**data)


def test_a_null_status_is_refused():
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(status=None))


# ---------------------------------------------------------------------------
# 4. The submission timestamp must be timezone-aware
# ---------------------------------------------------------------------------


def test_a_timezone_aware_timestamp_is_accepted():
    response = CandidateAssessmentSubmissionResponse(**response_data())

    assert response.submitted_at.utcoffset() == timedelta(hours=3, minutes=30)


def test_a_utc_timestamp_is_accepted():
    response = CandidateAssessmentSubmissionResponse(
        **response_data(submitted_at=SUBMITTED_AT.astimezone(timezone.utc))
    )

    assert response.submitted_at.utcoffset() == timedelta(0)


def test_a_naive_timestamp_is_refused():
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(
            **response_data(submitted_at=SUBMITTED_AT.replace(tzinfo=None))
        )


def test_a_missing_timestamp_is_refused():
    data = response_data()
    del data["submitted_at"]

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**data)


def test_a_naive_timestamp_string_is_refused():
    """A transport string is accepted only when it carries its offset."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(
            **response_data(submitted_at="2026-12-05T12:30:00")
        )


def test_an_aware_timestamp_string_keeps_its_offset():
    """An ISO string with an offset is the same instant, not a different rule."""

    response = CandidateAssessmentSubmissionResponse(
        **response_data(submitted_at="2026-12-05T12:30:00+03:30")
    )

    assert response.submitted_at.utcoffset() == timedelta(hours=3, minutes=30)


@pytest.mark.parametrize("value", ["not-a-timestamp", [], {}, True])
def test_a_non_timestamp_value_is_refused(value):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(submitted_at=value))


@pytest.mark.parametrize("epoch", [0, 12345, -1, 1700000000])
def test_an_integer_unix_timestamp_is_refused(epoch):
    """A bare integer is never read as an epoch-derived submission instant."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(submitted_at=epoch))


@pytest.mark.parametrize("epoch", [0.0, 1.5, -1.0, 1700000000.25])
def test_a_floating_point_unix_timestamp_is_refused(epoch):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(submitted_at=epoch))


def test_a_decimal_unix_timestamp_is_refused():
    """``Decimal`` is a numeric type too, and Pydantic would coerce it as well."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(
            **response_data(submitted_at=Decimal("12345"))
        )


def test_a_zero_epoch_is_refused_rather_than_read_as_1970():
    """The specific failure this rule closes: ``0`` becoming a valid instant."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(submitted_at=0))


def test_a_negative_epoch_is_refused_rather_than_read_as_a_pre_epoch_date():
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(submitted_at=-86400))


# ---------------------------------------------------------------------------
# 5. The unanswered-question count is a strict non-negative integer
# ---------------------------------------------------------------------------


def test_zero_unanswered_questions_is_accepted():
    """A candidate who answered everything is a real and expected outcome."""

    response = CandidateAssessmentSubmissionResponse(
        **response_data(unanswered_question_count=0)
    )

    assert response.unanswered_question_count == 0


@pytest.mark.parametrize("count", [1, SOME_UNANSWERED, 20, 9007199254740993])
def test_positive_unanswered_counts_are_accepted(count):
    """FR-22: leaving questions unanswered does not prevent the submission."""

    response = CandidateAssessmentSubmissionResponse(
        **response_data(unanswered_question_count=count)
    )

    assert response.unanswered_question_count == count


@pytest.mark.parametrize("count", [-1, -4, -9007199254740993])
def test_negative_unanswered_counts_are_refused(count):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(
            **response_data(unanswered_question_count=count)
        )


@pytest.mark.parametrize("count", [True, False, "4", 2.5, 0.0, None])
def test_a_non_integer_unanswered_count_is_refused(count):
    """A count is not a coercion target: no boolean, string, or float stands in."""

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(
            **response_data(unanswered_question_count=count)
        )


def test_a_missing_unanswered_count_is_refused():
    data = response_data()
    del data["unanswered_question_count"]

    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**data)


# ---------------------------------------------------------------------------
# 6. Response serialization exposes no identifiers, key, score, or HR data
# ---------------------------------------------------------------------------


def test_the_serialized_response_carries_exactly_the_approved_fields():
    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    assert set(dumped) == {"status", "submitted_at", "unanswered_question_count"}


def test_the_serialized_response_exposes_no_identifier():
    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    for forbidden in (
        "attempt_id",
        "candidate_id",
        "exam_id",
        "exam_invitation_id",
        "invitation_id",
        "candidate_code",
        "token",
    ):
        assert forbidden not in dumped


def test_the_serialized_response_exposes_no_answer_key_or_correctness():
    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    for forbidden in (
        "is_correct",
        "correct",
        "correct_option_id",
        "answer_key",
        "answer",
        "answers",
    ):
        assert forbidden not in dumped


def test_the_serialized_response_exposes_no_score():
    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    for forbidden in ("official_score", "max_score", "score", "points"):
        assert forbidden not in dumped


def test_the_serialized_response_exposes_no_hr_only_data():
    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    for forbidden in (
        "hr_decision",
        "hr_decided_by_id",
        "hr_decision_updated_at",
        "hr_notes",
    ):
        assert forbidden not in dumped


def test_the_serialized_response_exposes_no_per_question_detail():
    """The count is a count: it names no question and carries no content."""

    dumped = CandidateAssessmentSubmissionResponse(**response_data()).model_dump()

    for forbidden in (
        "questions",
        "unanswered_questions",
        "current_question_position",
        "position",
        "question_id",
        "exam_question_id",
    ):
        assert forbidden not in dumped


@pytest.mark.parametrize(
    "field,value",
    [
        ("attempt_id", 42),
        ("candidate_id", 7),
        ("exam_id", 3),
        ("exam_invitation_id", 11),
        ("token", "a" * 43),
        ("is_correct", True),
        ("correct_option_id", 18),
        ("answer_key", "B"),
        ("official_score", 18),
        ("max_score", 20),
        ("score", 18),
        ("hr_decision", "Accepted"),
        ("hr_decided_by_id", 5),
        ("hr_decision_updated_at", "2026-12-05T12:30:00+03:30"),
        ("questions", []),
        ("unanswered_questions", []),
        ("current_question_position", 3),
    ],
)
def test_the_response_cannot_carry_a_forbidden_field(field, value):
    with pytest.raises(ValidationError):
        CandidateAssessmentSubmissionResponse(**response_data(**{field: value}))


# ---------------------------------------------------------------------------
# 7. Through the HTTP validation layer: the strict convention at the boundary
# ---------------------------------------------------------------------------


def _client() -> TestClient:
    app = FastAPI()

    @app.post("/submit")
    def submit(  # pragma: no cover
        request: CandidateAssessmentSubmissionRequest,
    ) -> dict:
        return request.model_dump()

    return TestClient(app)


def test_http_layer_accepts_an_empty_body():
    response = _client().post("/submit", json={})

    assert response.status_code == 200
    assert response.json() == {}


def test_http_layer_refuses_a_smuggled_attempt_identifier():
    response = _client().post("/submit", json={"attempt_id": 42})

    assert response.status_code == 422


def test_http_layer_refuses_a_smuggled_status():
    response = _client().post("/submit", json={"status": "Submitted"})

    assert response.status_code == 422


def test_http_layer_refuses_a_smuggled_submission_instant():
    response = _client().post(
        "/submit", json={"submitted_at": "2026-12-05T12:30:00+03:30"}
    )

    assert response.status_code == 422


def test_http_layer_refuses_a_smuggled_score():
    response = _client().post("/submit", json={"official_score": 18})

    assert response.status_code == 422
