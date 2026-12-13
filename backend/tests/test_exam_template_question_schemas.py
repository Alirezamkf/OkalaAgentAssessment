"""Focused schema tests for Issue #67: template question contracts.

These are pure schema tests. No database, API, or storage is used.
"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.candidate_question import CandidateQuestion
from app.schemas.exam_template_question import (
    ExamTemplateQuestionCreate,
    ExamTemplateQuestionResponse,
)


def question_data(**overrides):
    data = {
        "question_text": "Which option is correct?",
        "score": 2,
        "position": 1,
        "options": [
            {"option_text": "First", "position": 1, "is_correct": True},
            {"option_text": "Second", "position": 2, "is_correct": False},
        ],
    }
    data.update(overrides)
    return data


def options(count: int, correct_count: int = 1, text: str = "Option"):
    return [
        {
            "option_text": f"{text} {index}",
            "position": index + 1,
            "is_correct": index < correct_count,
        }
        for index in range(count)
    ]


# --- Valid creation --------------------------------------------------------


def test_valid_creation_with_two_options():
    question = ExamTemplateQuestionCreate(**question_data())
    assert question.question_text == "Which option is correct?"
    assert question.score == 2
    assert question.position == 1
    assert len(question.options) == 2
    assert sum(option.is_correct for option in question.options) == 1


def test_valid_creation_with_six_options():
    question = ExamTemplateQuestionCreate(**question_data(options=options(6)))
    assert len(question.options) == 6
    assert sum(option.is_correct for option in question.options) == 1


def test_question_and_option_text_are_trimmed():
    question = ExamTemplateQuestionCreate(
        **question_data(
            question_text="  Trimmed question  ",
            options=[
                {"option_text": "  First  ", "position": 1, "is_correct": True},
                {"option_text": "  Second  ", "position": 2, "is_correct": False},
            ],
        )
    )
    assert question.question_text == "Trimmed question"
    assert [option.option_text for option in question.options] == ["First", "Second"]


# --- Option-count boundaries ----------------------------------------------


@pytest.mark.parametrize("count", [0, 1])
def test_rejects_fewer_than_two_options(count):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(options=options(count)))


def test_rejects_more_than_six_options():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(options=options(7)))


# --- Correctness -----------------------------------------------------------


def test_rejects_zero_correct_options():
    with pytest.raises(ValidationError, match="Exactly one option must be correct"):
        ExamTemplateQuestionCreate(**question_data(options=options(2, correct_count=0)))


def test_rejects_multiple_correct_options():
    with pytest.raises(ValidationError, match="Exactly one option must be correct"):
        ExamTemplateQuestionCreate(**question_data(options=options(2, correct_count=2)))


# --- Text validation -------------------------------------------------------


@pytest.mark.parametrize("text", ["", "   ", "\t\n"])
def test_rejects_empty_or_whitespace_question_text(text):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(question_text=text))


@pytest.mark.parametrize("text", ["", "   ", "\t\n"])
def test_rejects_empty_or_whitespace_option_text(text):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(
            **question_data(
                options=[
                    {"option_text": text, "position": 1, "is_correct": True},
                    {"option_text": "Valid", "position": 2, "is_correct": False},
                ]
            )
        )


# --- Score and position ----------------------------------------------------


@pytest.mark.parametrize("score", [0, -1])
def test_rejects_non_positive_score(score):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(score=score))


@pytest.mark.parametrize("position", [0, -1])
def test_rejects_non_positive_position(position):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(position=position))


def test_rejects_non_positive_option_position():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(
            **question_data(
                options=[
                    {"option_text": "First", "position": 0, "is_correct": True},
                    {"option_text": "Second", "position": 2, "is_correct": False},
                ]
            )
        )


# --- Image reference -------------------------------------------------------


def test_image_reference_is_optional():
    question = ExamTemplateQuestionCreate(**question_data())
    assert question.image_reference is None


def test_accepts_opaque_image_reference():
    reference = "qimg_v1_9f8e7d6c5b4a3210"
    question = ExamTemplateQuestionCreate(**question_data(image_reference=reference))
    assert question.image_reference == reference


@pytest.mark.parametrize("reference", ["", "   ", "\t\n"])
def test_rejects_blank_image_reference(reference):
    with pytest.raises(ValidationError, match="must not be blank"):
        ExamTemplateQuestionCreate(**question_data(image_reference=reference))


def test_rejects_too_long_image_reference():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(image_reference="x" * 501))


# --- Strictness and ownership ---------------------------------------------


def test_rejects_client_supplied_template_id():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(exam_template_id=42))


def test_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionCreate(**question_data(correct_option_id=1))


# --- HR response -----------------------------------------------------------


def hr_question_object():
    return SimpleNamespace(
        id=7,
        question_text="HR-only question",
        score=3,
        image_reference="qimg_v1_opaque",
        position=1,
        options=[
            SimpleNamespace(id=10, option_text="A", position=1, is_correct=True),
            SimpleNamespace(id=11, option_text="B", position=2, is_correct=False),
        ],
    )


def test_hr_response_exposes_correctness_and_score():
    response = ExamTemplateQuestionResponse.model_validate(hr_question_object())
    assert response.score == 3
    assert response.options[0].is_correct is True
    assert response.options[1].is_correct is False


# --- Candidate-facing schema and separation --------------------------------


def test_candidate_question_accepts_only_safe_fields():
    question = CandidateQuestion(
        id=7,
        question_text="Candidate question",
        image_reference="qimg_v1_opaque",
        position=1,
        options=[
            {"id": 10, "option_text": "A", "position": 1},
            {"id": 11, "option_text": "B", "position": 2},
        ],
    )
    assert question.id == 7
    assert question.image_reference == "qimg_v1_opaque"
    assert len(question.options) == 2


def test_candidate_question_rejects_correctness_flag():
    with pytest.raises(ValidationError):
        CandidateQuestion(
            id=7,
            question_text="Candidate question",
            position=1,
            options=[
                {"id": 10, "option_text": "A", "position": 1, "is_correct": True},
                {"id": 11, "option_text": "B", "position": 2, "is_correct": False},
            ],
        )


def test_candidate_question_rejects_score_and_template_metadata():
    with pytest.raises(ValidationError):
        CandidateQuestion(
            id=7,
            question_text="Candidate question",
            position=1,
            score=3,
            exam_template_id=42,
            options=[
                {"id": 10, "option_text": "A", "position": 1},
                {"id": 11, "option_text": "B", "position": 2},
            ],
        )


def test_candidate_serialization_does_not_leak_correctness_score_or_template():
    question = CandidateQuestion(
        id=7,
        question_text="Candidate question",
        image_reference="qimg_v1_opaque",
        position=1,
        options=[
            {"id": 10, "option_text": "A", "position": 1},
            {"id": 11, "option_text": "B", "position": 2},
        ],
    )
    payload = question.model_dump()
    assert set(payload) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }
    assert all(set(option) == {"id", "option_text", "position"} for option in payload["options"])
    serialized = question.model_dump_json()
    for forbidden in ("is_correct", "score", "exam_template_id", "template", "answer"):
        assert forbidden not in serialized


def test_candidate_schema_from_attributes_ignores_extra_orm_attributes():
    question = CandidateQuestion.model_validate(hr_question_object())
    payload = question.model_dump()
    assert set(payload) == {
        "id",
        "question_text",
        "image_reference",
        "position",
        "selected_option_id",
        "options",
    }
    assert all("is_correct" not in option for option in payload["options"])
