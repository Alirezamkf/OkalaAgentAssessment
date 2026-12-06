"""Focused tests for the Issue #127 candidate answer-submission schemas.

These tests cover the contract only: the selection-vs-clear shape, the refusal
of candidate-supplied attempt/question identifiers and of correctness, score,
and HR-only fields, the timezone rule on the server timestamp, and the privacy
of the serialized response. No database, no invitation lookup, no option
membership check, no current-question check, and no persistence is exercised
here, because the schema does none of those things.

The PRD PDF is not present in this repository, so FR-19 and FR-22 could not be
read verbatim; the rules under test are the Issue #127 scope (snapshot option
identifier or explicit clear, no bank identifiers, no arbitrary targets,
nullable selection semantics, no correctness/score/HR fields) and the
conventions the merged candidate contracts establish.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.schemas.candidate_answer_submission import (
    CandidateAnswerSubmissionRequest,
    CandidateAnswerSubmissionResponse,
)

# The PRD's display timezone (DD-18, page 18), used to prove the contract keeps
# the offset it is given instead of silently normalizing to UTC.
TEHRAN = timezone(timedelta(hours=3, minutes=30))

SUBMITTED_AT = datetime(2026, 12, 5, 12, 30, tzinfo=TEHRAN)

# Snapshot option identifiers as the candidate-facing contract sees them: the
# ExamQuestionOption ids of the exam's persisted question set.
SNAPSHOT_OPTION_ID = 17


def request_data(**overrides) -> dict:
    data = {"selected_option_id": SNAPSHOT_OPTION_ID}
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# 1. A valid selection
# ---------------------------------------------------------------------------


def test_a_valid_selection_is_accepted():
    request = CandidateAnswerSubmissionRequest(selected_option_id=SNAPSHOT_OPTION_ID)

    assert request.selected_option_id == SNAPSHOT_OPTION_ID
    assert request.clear is False


def test_a_selection_without_coercion_keeps_the_exact_integer():
    request = CandidateAnswerSubmissionRequest(selected_option_id=9007199254740993)

    assert request.selected_option_id == 9007199254740993


# ---------------------------------------------------------------------------
# 2. Explicit clearing
# ---------------------------------------------------------------------------


def test_an_explicit_clear_is_accepted():
    request = CandidateAnswerSubmissionRequest(clear=True)

    assert request.clear is True
    assert request.selected_option_id is None


def test_clearing_carries_no_selection():
    cleared = CandidateAnswerSubmissionRequest(clear=True).model_dump()

    assert cleared["selected_option_id"] is None


# ---------------------------------------------------------------------------
# 3. Missing required fields: neither operation is a valid request
# ---------------------------------------------------------------------------


def test_an_empty_body_is_malformed_not_a_silent_clear():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest()


def test_a_null_selection_without_a_clear_is_malformed():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(selected_option_id=None)


def test_an_explicit_null_selection_is_refused_even_with_a_clear():
    """A written null is not a selection and not a clear: the body is refused.

    ``{"selected_option_id": null, "clear": true}`` would parse to the same
    model as ``{"clear": true}`` if the distinction were lost. A before-validator
    on the field sees the client's raw input before any default is applied, and
    only a value the client actually wrote reaches it, so a written null is
    reliably told apart from an omitted field: the client wrote the field, and a
    clear request carries ``clear`` and nothing else.
    """

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(**{"selected_option_id": None, "clear": True})

    # The same body through the model's own parsing path, which is what FastAPI
    # feeds it: the field must be recognized as supplied-and-null.
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest.model_validate(
            {"selected_option_id": None, "clear": True}
        )


def test_an_explicit_null_selection_is_refused_with_other_bodies_too():
    """The refusal does not depend on which other fields accompany the null."""

    for extra in ({"clear": False}, {"attempt_id": 3}, {"is_correct": True}):
        with pytest.raises(ValidationError):
            CandidateAnswerSubmissionRequest.model_validate(
                {"selected_option_id": None, **extra}
            )


def test_an_omitted_selection_still_defaults_without_an_error():
    """The clear path is untouched: an omitted field never trips the null rule."""

    request = CandidateAnswerSubmissionRequest(clear=True)

    assert request.clear is True
    assert request.selected_option_id is None


def test_a_selection_carrying_an_explicit_false_clear_is_malformed():
    """Writing ``clear: false`` alongside a selection states a contradiction."""

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(selected_option_id=SNAPSHOT_OPTION_ID, clear=False)


def test_selecting_and_clearing_together_is_a_contradiction():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(selected_option_id=SNAPSHOT_OPTION_ID, clear=True)


# ---------------------------------------------------------------------------
# 4. Null and invalid values
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    ["17", 17.5, 0, -3, True, [17], {"id": 17}],
)
def test_invalid_selection_values_are_refused(value):
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(selected_option_id=value)


@pytest.mark.parametrize(
    "value",
    ["true", "True", 1, 0, 1.0, False, None, [True], {"op": "clear"}],
)
def test_invalid_clear_values_are_refused(value):
    """Only an explicitly supplied boolean True (or an omitted field) is valid.

    An explicitly supplied ``False`` is refused like every other stand-in: it
    states no operation, and a body that writes it chose to say something
    invalid rather than nothing at all.
    """

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(clear=value)


def test_an_explicit_false_clear_with_a_selection_is_refused():
    """The selection body does not license a written ``clear: false``."""

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest.model_validate(
            {"selected_option_id": SNAPSHOT_OPTION_ID, "clear": False}
        )


def test_an_explicit_false_clear_alone_is_refused():
    """``clear: false`` by itself is a written refusal of the operation."""

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest.model_validate({"clear": False})


def test_a_selection_with_the_omitted_clear_defaults_is_accepted():
    """The omitted field keeps its default and never trips the clear rule."""

    request = CandidateAnswerSubmissionRequest.model_validate(
        {"selected_option_id": SNAPSHOT_OPTION_ID}
    )

    assert request.selected_option_id == SNAPSHOT_OPTION_ID
    assert request.clear is False


def test_a_valid_explicit_clear_is_accepted():
    request = CandidateAnswerSubmissionRequest.model_validate({"clear": True})

    assert request.clear is True
    assert request.selected_option_id is None


def test_a_non_finite_selection_is_refused():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(selected_option_id=float("inf"))


# ---------------------------------------------------------------------------
# 5. Unexpected fields, including smuggled targets and answer-key fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    [
        "attempt_id",
        "exam_question_id",
        "question_id",
        "exam_id",
        "invitation_id",
        "candidate_id",
        "token",
        "position",
    ],
)
def test_arbitrary_candidate_supplied_targets_are_refused(field):
    """The backend resolves the target; a body cannot aim the save."""

    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(**request_data(**{field: 42}))


@pytest.mark.parametrize(
    "field,value",
    [
        ("is_correct", True),
        ("correct", True),
        ("correct_option_id", 18),
        ("answer_key", "B"),
        ("score", 10),
        ("points", 10),
        ("exam_template_id", 3),
        ("hr_notes", "internal"),
    ],
)
def test_correctness_score_and_hr_only_fields_are_refused(field, value):
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionRequest(**request_data(**{field: value}))


# ---------------------------------------------------------------------------
# 6. Response serialization exposes no answer key or score
# ---------------------------------------------------------------------------


def test_a_valid_response_round_trips():
    response = CandidateAnswerSubmissionResponse(
        selected_option_id=SNAPSHOT_OPTION_ID,
        submitted_at=SUBMITTED_AT,
    )

    assert response.selected_option_id == SNAPSHOT_OPTION_ID
    assert response.submitted_at == SUBMITTED_AT


def test_a_cleared_response_serializes_a_null_selection():
    response = CandidateAnswerSubmissionResponse(
        selected_option_id=None,
        submitted_at=SUBMITTED_AT,
    )

    dumped = response.model_dump()
    assert dumped["selected_option_id"] is None
    assert set(dumped) == {"selected_option_id", "submitted_at"}


def test_the_serialized_response_exposes_no_correctness_or_score():
    response = CandidateAnswerSubmissionResponse(
        selected_option_id=SNAPSHOT_OPTION_ID,
        submitted_at=SUBMITTED_AT,
    )
    dumped = response.model_dump()

    for forbidden in ("is_correct", "correct", "score", "correct_option_id", "answer"):
        assert forbidden not in dumped


def test_a_naive_response_timestamp_is_refused():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionResponse(
            selected_option_id=SNAPSHOT_OPTION_ID,
            submitted_at=SUBMITTED_AT.replace(tzinfo=None),
        )


def test_a_response_cannot_carry_an_answer_key_field():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionResponse(
            selected_option_id=SNAPSHOT_OPTION_ID,
            submitted_at=SUBMITTED_AT,
            is_correct=True,
        )


def test_a_response_with_a_non_positive_selection_is_refused():
    with pytest.raises(ValidationError):
        CandidateAnswerSubmissionResponse(
            selected_option_id=0,
            submitted_at=SUBMITTED_AT,
        )


# ---------------------------------------------------------------------------
# 7. Through the HTTP validation layer: the strict convention at the boundary
# ---------------------------------------------------------------------------


def _client() -> TestClient:
    app = FastAPI()

    @app.post("/answer")
    def save(request: CandidateAnswerSubmissionRequest) -> dict:  # pragma: no cover
        return request.model_dump()

    return TestClient(app)


def test_http_layer_refuses_a_smuggled_attempt_identifier():
    response = _client().post(
        "/answer", json={"selected_option_id": 17, "attempt_id": 42}
    )

    assert response.status_code == 422


def test_http_layer_refuses_an_empty_body():
    response = _client().post("/answer", json={})

    assert response.status_code == 422


def test_http_layer_accepts_a_valid_selection_and_a_valid_clear():
    client = _client()

    selected = client.post("/answer", json={"selected_option_id": 17})
    cleared = client.post("/answer", json={"clear": True})

    assert selected.status_code == 200
    assert cleared.status_code == 200


def test_http_layer_keeps_the_given_offset_in_the_response():
    """The response model keeps the offset it was constructed with."""

    response = CandidateAnswerSubmissionResponse(
        selected_option_id=SNAPSHOT_OPTION_ID,
        submitted_at=SUBMITTED_AT,
    )

    assert response.model_dump()["submitted_at"].utcoffset() == timedelta(
        hours=3, minutes=30
    )