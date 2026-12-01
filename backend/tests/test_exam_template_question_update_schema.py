"""Focused schema tests for Issue #69: template question partial update.

These are pure schema tests. No database, API, service, or storage is used.

The contract under test has three states per field, and most of these tests
exist to keep them apart:

* omitted, where the field is absent from ``model_fields_set`` and
  ``model_dump(exclude_unset=True)`` omits it, so a caller leaves the persisted
  value alone;
* explicit ``null``, which is rejected for every NOT NULL column and accepted
  only for the nullable ``image_reference``;
* supplied, which replaces the persisted value.

``options`` is the case that matters most: an omitted collection must stay
``None`` and must never be read as an empty replacement, while a supplied
collection is a complete replacement that FR-02 validates as a whole.
"""

import pytest
from pydantic import ValidationError

from app.schemas.exam_template_question import (
    MAX_OPTIONS,
    MIN_OPTIONS,
    ExamTemplateQuestionCreate,
)
from app.schemas.exam_template_question_update import (
    ExamTemplateQuestionUpdate,
    TemplateQuestionOptionUpdate,
)


def option_data(count: int, *, correct_count: int = 1, text: str = "Option") -> list[dict]:
    return [
        {
            "option_text": f"{text} {index}",
            "position": index + 1,
            "is_correct": index < correct_count,
        }
        for index in range(count)
    ]


def update_data(**overrides) -> dict:
    data = {
        "question_text": "Which option is correct?",
        "score": 2,
        "position": 1,
        "options": option_data(2),
    }
    data.update(overrides)
    return data


# --- Omission versus supply ------------------------------------------------


def test_an_empty_payload_is_valid_and_supplies_nothing():
    update = ExamTemplateQuestionUpdate()

    assert update.model_fields_set == set()
    assert update.model_dump(exclude_unset=True) == {}


def test_an_empty_payload_leaves_every_field_none():
    update = ExamTemplateQuestionUpdate()

    assert update.question_text is None
    assert update.score is None
    assert update.image_reference is None
    assert update.position is None
    assert update.options is None


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("question_text", "Updated question"),
        ("score", 4),
        ("position", 3),
        ("image_reference", "qimg_v1_updated"),
    ],
)
def test_each_field_can_be_supplied_independently(field_name, value):
    update = ExamTemplateQuestionUpdate(**{field_name: value})

    assert update.model_fields_set == {field_name}
    assert getattr(update, field_name) == value
    # Nothing else leaks into the persisted payload.
    assert update.model_dump(exclude_unset=True) == {field_name: value}


def test_options_can_be_supplied_independently():
    update = ExamTemplateQuestionUpdate(options=option_data(3))

    assert update.model_fields_set == {"options"}
    assert len(update.options) == 3
    dumped = update.model_dump(exclude_unset=True)
    assert set(dumped) == {"options"}
    assert len(dumped["options"]) == 3


def test_an_omitted_field_is_absent_from_the_dumped_payload():
    update = ExamTemplateQuestionUpdate(score=5)

    dumped = update.model_dump(exclude_unset=True)

    assert dumped == {"score": 5}
    assert "question_text" not in dumped
    assert "position" not in dumped
    assert "options" not in dumped
    assert "image_reference" not in dumped


def test_a_full_payload_supplies_every_field():
    update = ExamTemplateQuestionUpdate(**update_data(image_reference="qimg_v1_x"))

    assert update.model_fields_set == {
        "question_text",
        "score",
        "image_reference",
        "position",
        "options",
    }
    dumped = update.model_dump(exclude_unset=True)
    assert set(dumped) == {
        "question_text",
        "score",
        "image_reference",
        "position",
        "options",
    }


# --- Omitted options must not become an empty replacement ------------------


def test_omitted_options_stay_none_and_are_not_an_empty_collection():
    """The defect this guards against: omission read as "replace with nothing"."""

    update = ExamTemplateQuestionUpdate(score=3)

    assert update.options is None
    assert update.options != []
    assert "options" not in update.model_dump(exclude_unset=True)


def test_omitted_options_do_not_trigger_the_option_count_rules():
    """A payload that says nothing about options must not be judged on them."""

    update = ExamTemplateQuestionUpdate(question_text="Only the text changed")

    assert update.options is None
    assert update.model_fields_set == {"question_text"}


def test_omitted_options_do_not_trigger_the_one_correct_option_rule():
    """With no replacement collection there is nothing to count."""

    update = ExamTemplateQuestionUpdate(score=1, position=2)

    assert update.options is None


# --- Explicit null ---------------------------------------------------------


@pytest.mark.parametrize(
    "field_name",
    ["question_text", "score", "position", "options"],
)
def test_explicit_null_is_rejected_for_not_null_columns(field_name):
    with pytest.raises(ValidationError, match="must not be null"):
        ExamTemplateQuestionUpdate(**{field_name: None})


def test_explicit_null_for_image_reference_is_accepted_to_clear_the_image():
    """``image_reference`` is nullable, so null is meaningful, not an error."""

    update = ExamTemplateQuestionUpdate(image_reference=None)

    assert update.image_reference is None
    assert update.model_fields_set == {"image_reference"}
    assert update.model_dump(exclude_unset=True) == {"image_reference": None}


def test_omitted_image_reference_differs_from_an_explicit_null():
    omitted = ExamTemplateQuestionUpdate(score=2)
    explicit = ExamTemplateQuestionUpdate(score=2, image_reference=None)

    assert "image_reference" not in omitted.model_dump(exclude_unset=True)
    assert explicit.model_dump(exclude_unset=True)["image_reference"] is None


# --- Option collection boundaries -----------------------------------------


@pytest.mark.parametrize("count", [MIN_OPTIONS, 6])
def test_accepts_the_option_count_boundaries(count):
    update = ExamTemplateQuestionUpdate(options=option_data(count))

    assert len(update.options) == count
    assert sum(1 for option in update.options if option.is_correct) == 1


@pytest.mark.parametrize("count", [0, 1])
def test_rejects_fewer_than_two_options(count):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(options=option_data(count))


def test_rejects_more_than_six_options():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(options=option_data(7))


def test_an_explicitly_empty_options_collection_is_rejected():
    """``[]`` is a supplied replacement, and a replacement needs 2 to 6 options."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(options=[])


# --- Correctness -----------------------------------------------------------


def test_rejects_zero_correct_options():
    with pytest.raises(ValidationError, match="Exactly one option must be correct"):
        ExamTemplateQuestionUpdate(options=option_data(2, correct_count=0))


def test_rejects_multiple_correct_options():
    with pytest.raises(ValidationError, match="Exactly one option must be correct"):
        ExamTemplateQuestionUpdate(options=option_data(3, correct_count=2))


@pytest.mark.parametrize(
    "value",
    [1, 0, "true", "false", "True", "False", 1.0, 0.0],
)
def test_rejects_non_boolean_correctness_flags(value):
    """Lax coercion would turn ``"false"`` into ``True`` and satisfy the rule."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": "A", "position": 1, "is_correct": value},
                {"option_text": "B", "position": 2, "is_correct": False},
            ]
        )


def test_a_string_false_flag_cannot_satisfy_the_one_correct_rule():
    """The specific exploit: only "correct" option flagged with the string "false"."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": "A", "position": 1, "is_correct": "false"},
                {"option_text": "B", "position": 2, "is_correct": False},
            ]
        )


def test_real_booleans_are_accepted():
    update = ExamTemplateQuestionUpdate(
        options=[
            {"option_text": "A", "position": 1, "is_correct": False},
            {"option_text": "B", "position": 2, "is_correct": True},
        ]
    )

    assert [option.is_correct for option in update.options] == [False, True]


# --- Option text and position ---------------------------------------------


@pytest.mark.parametrize("text", ["", "   ", "\t\n"])
def test_rejects_empty_or_whitespace_option_text(text):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": text, "position": 1, "is_correct": True},
                {"option_text": "Valid", "position": 2, "is_correct": False},
            ]
        )


def test_option_text_is_trimmed():
    update = ExamTemplateQuestionUpdate(
        options=[
            {"option_text": "  First  ", "position": 1, "is_correct": True},
            {"option_text": "  Second  ", "position": 2, "is_correct": False},
        ]
    )

    assert [option.option_text for option in update.options] == ["First", "Second"]


@pytest.mark.parametrize("position", [0, -1])
def test_rejects_non_positive_option_position(position):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": "A", "position": position, "is_correct": True},
                {"option_text": "B", "position": 2, "is_correct": False},
            ]
        )


def test_rejects_a_boolean_option_position():
    """``True`` is an ``int`` subclass; a strict int must refuse it."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": "A", "position": True, "is_correct": True},
                {"option_text": "B", "position": 2, "is_correct": False},
            ]
        )


def test_option_fields_are_all_required():
    with pytest.raises(ValidationError):
        TemplateQuestionOptionUpdate(option_text="A", position=1)


# --- Question text, score, and position -----------------------------------


@pytest.mark.parametrize("text", ["", "   ", "\t\n"])
def test_rejects_empty_or_whitespace_question_text(text):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(question_text=text)


def test_question_text_is_trimmed():
    update = ExamTemplateQuestionUpdate(question_text="  Trimmed  ")

    assert update.question_text == "Trimmed"


@pytest.mark.parametrize("score", [0, -1, -100])
def test_rejects_non_positive_score(score):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(score=score)


@pytest.mark.parametrize("position", [0, -1])
def test_rejects_non_positive_question_position(position):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(position=position)


@pytest.mark.parametrize("field_name", ["score", "position"])
def test_rejects_a_boolean_integer_field(field_name):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(**{field_name: True})


@pytest.mark.parametrize("field_name", ["score", "position"])
@pytest.mark.parametrize("value", [2.5, "3"])
def test_rejects_non_integer_numeric_fields(field_name, value):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(**{field_name: value})


# --- Image reference -------------------------------------------------------


def test_accepts_an_opaque_image_reference():
    reference = "qimg_v1_9f8e7d6c5b4a3210"
    update = ExamTemplateQuestionUpdate(image_reference=reference)

    assert update.image_reference == reference


@pytest.mark.parametrize("reference", ["", "   ", "\t\n"])
def test_rejects_blank_image_reference(reference):
    with pytest.raises(ValidationError, match="must not be blank"):
        ExamTemplateQuestionUpdate(image_reference=reference)


def test_rejects_too_long_image_reference():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(image_reference="x" * 501)


# --- Ownership and extra fields -------------------------------------------


def test_rejects_a_client_supplied_template_id():
    """A question must not be movable to another template."""

    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(**update_data(exam_template_id=42))


def test_rejects_a_client_supplied_template_object():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(**update_data(template={"id": 42}))


@pytest.mark.parametrize(
    "field_name, value",
    [
        ("id", 7),
        ("created_at", "2026-12-01T00:00:00+00:00"),
        ("updated_at", "2026-12-01T00:00:00+00:00"),
        ("exam_id", 3),
        ("correct_option_id", 1),
        ("answer_key", "A"),
    ],
)
def test_rejects_unknown_and_system_managed_fields(field_name, value):
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(**update_data(**{field_name: value}))


def test_rejects_unknown_fields_inside_an_option():
    with pytest.raises(ValidationError):
        ExamTemplateQuestionUpdate(
            options=[
                {"option_text": "A", "position": 1, "is_correct": True, "id": 10},
                {"option_text": "B", "position": 2, "is_correct": False},
            ]
        )


def test_the_update_contract_has_no_template_or_identity_field():
    assert set(ExamTemplateQuestionUpdate.model_fields) == {
        "question_text",
        "score",
        "image_reference",
        "position",
        "options",
    }


# --- Replacement semantics -------------------------------------------------


def test_a_supplied_collection_is_a_complete_replacement():
    """Every supplied option is present in full, not merged with anything."""

    update = ExamTemplateQuestionUpdate(
        options=[
            {"option_text": "New A", "position": 1, "is_correct": False},
            {"option_text": "New B", "position": 2, "is_correct": True},
            {"option_text": "New C", "position": 3, "is_correct": False},
        ]
    )

    dumped = update.model_dump(exclude_unset=True)
    assert len(dumped["options"]) == 3
    assert [option["option_text"] for option in dumped["options"]] == [
        "New A",
        "New B",
        "New C",
    ]
    assert [option["is_correct"] for option in dumped["options"]] == [
        False,
        True,
        False,
    ]


def test_a_replacement_collection_is_validated_as_a_whole():
    """The one-correct rule spans the collection, not each option separately."""

    with pytest.raises(ValidationError, match="Exactly one option must be correct"):
        ExamTemplateQuestionUpdate(options=option_data(6, correct_count=3))


def test_duplicate_option_positions_are_not_rejected_by_the_schema():
    """Documented boundary: the database enforces per-question option positions.

    The schema validates a replacement collection in isolation and cannot see
    the persisted options, so it does not own this rule. This test records that
    deliberately rather than leaving it to be discovered later.
    """

    update = ExamTemplateQuestionUpdate(
        options=[
            {"option_text": "A", "position": 1, "is_correct": True},
            {"option_text": "B", "position": 1, "is_correct": False},
        ]
    )

    assert [option.position for option in update.options] == [1, 1]


# --- Relationship to the creation contract --------------------------------


def test_the_update_contract_shares_the_creation_option_boundaries():
    """A collection valid on creation must be valid on update, and vice versa."""

    for count in (MIN_OPTIONS, 3, MAX_OPTIONS):
        create = ExamTemplateQuestionCreate(**update_data(options=option_data(count)))
        update = ExamTemplateQuestionUpdate(options=option_data(count))
        assert len(create.options) == len(update.options) == count


def test_both_contracts_reject_the_same_invalid_option_counts():
    for count in (0, 1, 7):
        with pytest.raises(ValidationError):
            ExamTemplateQuestionCreate(**update_data(options=option_data(count)))
        with pytest.raises(ValidationError):
            ExamTemplateQuestionUpdate(options=option_data(count))


def test_both_contracts_reject_the_same_invalid_correctness_counts():
    for correct_count in (0, 2):
        with pytest.raises(ValidationError):
            ExamTemplateQuestionCreate(
                **update_data(options=option_data(3, correct_count=correct_count))
            )
        with pytest.raises(ValidationError):
            ExamTemplateQuestionUpdate(
                options=option_data(3, correct_count=correct_count)
            )


def test_the_update_contract_is_importable_from_the_schemas_package():
    from app.schemas import (
        ExamTemplateQuestionUpdate as ExportedUpdate,
        TemplateQuestionOptionUpdate as ExportedOption,
    )

    assert ExportedUpdate is ExamTemplateQuestionUpdate
    assert ExportedOption is TemplateQuestionOptionUpdate
