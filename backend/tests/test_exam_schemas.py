"""Focused schema tests for Issue #62: exam create, update, and response contracts.

These are pure schema tests. No database, API, service, or storage is used.

The rules under test come from the approved PRD: FR-04 (duration is an integer
from 20 through 25 minutes, default 25), FR-08 (the availability window ends
strictly after it starts), FR-10 (HR supplies the window), FR-01 (only
questions, duration, and the window are editable before the first attempt), and
sections 5.1.2 / 6.1 (an exam is created in ``Created`` status).
"""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from app.models.exam import Exam, ExamStatus
from app.schemas.exam import (
    DEFAULT_DURATION_MINUTES,
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    ExamCreateRequest,
    ExamCreateResponse,
    ExamResponse,
    ExamUpdateRequest,
)

TEHRAN = timezone(timedelta(hours=3, minutes=30))


def create_payload(**overrides):
    data = {
        "name": "20261201",
        "exam_template_id": 1,
        "duration_minutes": 25,
        "available_from": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        "available_until": datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc),
    }
    data.update(overrides)
    return data


# --- Create request: valid payloads ----------------------------------------


def test_valid_complete_create_request():
    request = ExamCreateRequest(**create_payload())

    assert request.name == "20261201"
    assert request.exam_template_id == 1
    assert request.duration_minutes == 25
    assert request.available_from == datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    assert request.available_until == datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc)


def test_duration_defaults_to_twenty_five_when_omitted():
    payload = create_payload()
    del payload["duration_minutes"]

    request = ExamCreateRequest(**payload)

    assert request.duration_minutes == 25
    assert DEFAULT_DURATION_MINUTES == 25
    assert "duration_minutes" not in request.model_fields_set


def test_duration_lower_boundary_twenty_is_accepted():
    assert ExamCreateRequest(**create_payload(duration_minutes=20)).duration_minutes == 20


def test_duration_upper_boundary_twenty_five_is_accepted():
    assert ExamCreateRequest(**create_payload(duration_minutes=25)).duration_minutes == 25


def test_every_duration_in_the_approved_range_is_accepted():
    for minutes in range(MIN_DURATION_MINUTES, MAX_DURATION_MINUTES + 1):
        assert ExamCreateRequest(**create_payload(duration_minutes=minutes)).duration_minutes == minutes


def test_supplied_timezone_offset_is_preserved_not_forced_to_tehran():
    request = ExamCreateRequest(
        **create_payload(
            available_from=datetime(2026, 12, 1, 9, 0, tzinfo=TEHRAN),
            available_until=datetime(2026, 12, 1, 17, 0, tzinfo=TEHRAN),
        )
    )

    assert request.available_from.utcoffset() == timedelta(hours=3, minutes=30)
    assert request.available_until.utcoffset() == timedelta(hours=3, minutes=30)


def test_mixed_offsets_are_compared_as_instants():
    # 09:00 UTC is 12:30 Tehran, so a Tehran end of 13:00 is still later.
    request = ExamCreateRequest(
        **create_payload(
            available_from=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            available_until=datetime(2026, 12, 1, 13, 0, tzinfo=TEHRAN),
        )
    )

    assert request.available_until > request.available_from


# --- Create request: duration rejections -----------------------------------


@pytest.mark.parametrize("minutes", [19, 26, 0, -1, 100])
def test_duration_outside_the_approved_range_is_rejected(minutes):
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(duration_minutes=minutes))


@pytest.mark.parametrize("value", [22.5, "22", True, False, [22], {"minutes": 22}])
def test_non_integer_duration_is_rejected(value):
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(duration_minutes=value))


def test_null_duration_is_rejected_on_create():
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(duration_minutes=None))


# --- Create request: availability window rejections ------------------------


def test_equal_timestamps_are_rejected():
    moment = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)

    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(available_from=moment, available_until=moment))


def test_reversed_timestamps_are_rejected():
    with pytest.raises(ValidationError):
        ExamCreateRequest(
            **create_payload(
                available_from=datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc),
                available_until=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            )
        )


def test_naive_available_from_is_rejected():
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(available_from=datetime(2026, 12, 1, 9, 0)))


def test_naive_available_until_is_rejected():
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(available_until=datetime(2026, 12, 1, 17, 0)))


def test_missing_availability_window_is_rejected():
    payload = create_payload()
    del payload["available_until"]

    with pytest.raises(ValidationError):
        ExamCreateRequest(**payload)


@pytest.mark.parametrize("value", [0, -1, True, 1.5, "1"])
def test_invalid_exam_template_id_is_rejected(value):
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(exam_template_id=value))


def test_missing_exam_template_id_is_rejected():
    payload = create_payload()
    del payload["exam_template_id"]

    with pytest.raises(ValidationError):
        ExamCreateRequest(**payload)


# --- Create request: name handling ----------------------------------------


@pytest.mark.parametrize("value", ["", "   ", "\t", "\n", "  \t \n "])
def test_blank_or_whitespace_only_name_is_rejected(value):
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(name=value))


def test_missing_name_is_rejected():
    payload = create_payload()
    del payload["name"]

    with pytest.raises(ValidationError):
        ExamCreateRequest(**payload)


def test_name_longer_than_two_hundred_characters_is_rejected():
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(name="a" * 201))


def test_name_of_exactly_two_hundred_characters_is_accepted():
    assert ExamCreateRequest(**create_payload(name="a" * 200)).name == "a" * 200


def test_name_length_is_measured_after_normalization():
    # 200 characters plus surrounding whitespace normalizes to exactly 200.
    request = ExamCreateRequest(**create_payload(name="   " + "a" * 200 + "   "))

    assert request.name == "a" * 200
    assert len(request.name) == 200


def test_name_whitespace_is_normalized():
    request = ExamCreateRequest(**create_payload(name="  Internship   Exam  Batch  "))

    assert request.name == "Internship Exam Batch"


def test_name_is_normalized_by_the_existing_helper_not_reimplemented():
    from app.services.exam_name import normalize_exam_name

    raw = "  Autumn\t\t2026   Intake  "

    assert ExamCreateRequest(**create_payload(name=raw)).name == normalize_exam_name(raw)


# --- Create request: client cannot control system-managed fields -----------


@pytest.mark.parametrize(
    "field, value",
    [
        ("id", 7),
        ("status", "Published"),
        ("created_by_hr_user_id", 3),
    ],
)
def test_system_managed_fields_are_rejected_on_create(field, value):
    with pytest.raises(ValidationError):
        ExamCreateRequest(**create_payload(**{field: value}))


def test_created_status_is_not_part_of_the_create_contract():
    assert "status" not in ExamCreateRequest.model_fields
    assert set(ExamCreateRequest.model_fields) == {
        "name",
        "exam_template_id",
        "duration_minutes",
        "available_from",
        "available_until",
    }


# --- Update request: partial semantics ------------------------------------


def test_empty_update_request_is_valid_and_dumps_empty():
    update = ExamUpdateRequest()

    assert update.model_dump(exclude_unset=True) == {}


def test_single_duration_update_dumps_only_that_field():
    update = ExamUpdateRequest(duration_minutes=22)

    assert update.model_dump(exclude_unset=True) == {"duration_minutes": 22}


def test_single_available_from_update_dumps_only_that_field():
    moment = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)
    update = ExamUpdateRequest(available_from=moment)

    assert update.model_dump(exclude_unset=True) == {"available_from": moment}


def test_single_available_until_update_dumps_only_that_field():
    moment = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
    update = ExamUpdateRequest(available_until=moment)

    assert update.model_dump(exclude_unset=True) == {"available_until": moment}


def test_full_update_dumps_all_supplied_fields():
    update = ExamUpdateRequest(
        duration_minutes=20,
        available_from=datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc),
        available_until=datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc),
    )

    assert set(update.model_dump(exclude_unset=True)) == {
        "duration_minutes",
        "available_from",
        "available_until",
    }


def test_omitted_fields_are_not_turned_into_explicit_none():
    update = ExamUpdateRequest(duration_minutes=21)

    assert update.available_from is None
    assert update.available_until is None
    assert "available_from" not in update.model_fields_set
    assert "available_until" not in update.model_fields_set


def test_explicit_null_is_rejected_because_columns_are_not_nullable():
    with pytest.raises(ValidationError):
        ExamUpdateRequest(duration_minutes=None)


def test_explicit_null_timestamp_is_rejected():
    with pytest.raises(ValidationError):
        ExamUpdateRequest(available_from=None)


# --- Update request: validation parity with create ------------------------


def test_update_duration_boundaries_are_accepted():
    assert ExamUpdateRequest(duration_minutes=20).duration_minutes == 20
    assert ExamUpdateRequest(duration_minutes=25).duration_minutes == 25


@pytest.mark.parametrize("minutes", [19, 26, 0, -1])
def test_update_duration_outside_range_is_rejected(minutes):
    with pytest.raises(ValidationError):
        ExamUpdateRequest(duration_minutes=minutes)


@pytest.mark.parametrize("value", [22.5, "22", True, False])
def test_update_non_integer_duration_is_rejected(value):
    with pytest.raises(ValidationError):
        ExamUpdateRequest(duration_minutes=value)


def test_update_naive_available_from_is_rejected():
    with pytest.raises(ValidationError):
        ExamUpdateRequest(available_from=datetime(2026, 12, 2, 8, 0))


def test_update_naive_available_until_is_rejected():
    with pytest.raises(ValidationError):
        ExamUpdateRequest(available_until=datetime(2026, 12, 2, 18, 0))


def test_update_rejects_equal_timestamps_when_both_supplied():
    moment = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)

    with pytest.raises(ValidationError):
        ExamUpdateRequest(available_from=moment, available_until=moment)


def test_update_rejects_reversed_timestamps_when_both_supplied():
    with pytest.raises(ValidationError):
        ExamUpdateRequest(
            available_from=datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc),
            available_until=datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc),
        )


def test_update_accepts_one_timestamp_alone_for_the_service_to_reconcile():
    # The schema cannot see the persisted counterpart, so a lone timestamp is
    # accepted and the update service (Issue #65) owns the cross-field check.
    later = ExamUpdateRequest(available_from=datetime(2099, 1, 1, 8, 0, tzinfo=timezone.utc))
    earlier = ExamUpdateRequest(available_until=datetime(1999, 1, 1, 8, 0, tzinfo=timezone.utc))

    assert later.model_dump(exclude_unset=True).keys() == {"available_from"}
    assert earlier.model_dump(exclude_unset=True).keys() == {"available_until"}


def test_update_accepts_ordered_timestamps_when_both_supplied():
    update = ExamUpdateRequest(
        available_from=datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc),
        available_until=datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc),
    )

    assert update.available_until > update.available_from


# --- Update request: excluded and system-managed fields -------------------


@pytest.mark.parametrize(
    "field, value",
    [
        ("name", "Renamed exam"),
        ("status", "Published"),
        ("id", 7),
        ("created_by_hr_user_id", 3),
        ("exam_template_id", 11),
    ],
)
def test_excluded_fields_are_rejected_on_update(field, value):
    with pytest.raises(ValidationError):
        ExamUpdateRequest(**{field: value})


def test_update_contract_exposes_only_the_fr01_editable_fields():
    # FR-01 authorizes questions, duration, and the window. Questions live in
    # their own tables, so the update contract carries duration and the window.
    assert set(ExamUpdateRequest.model_fields) == {
        "duration_minutes",
        "available_from",
        "available_until",
    }


def test_name_is_not_updatable_because_fr01_does_not_authorize_renaming():
    assert "name" not in ExamUpdateRequest.model_fields


# --- Response -------------------------------------------------------------


def test_response_exposes_the_expected_field_set():
    assert set(ExamResponse.model_fields) == {
        "id",
        "name",
        "exam_template_id",
        "duration_minutes",
        "available_from",
        "available_until",
        "status",
    }


def test_response_exposes_no_questions_options_or_answer_keys():
    exposed = set(ExamResponse.model_fields)
    forbidden = {
        "questions",
        "exam_questions",
        "options",
        "answer_key",
        "is_correct",
        "score",
        "created_by_hr_user_id",
    }

    assert exposed.isdisjoint(forbidden)


@pytest.mark.parametrize(
    "status, serialized",
    [
        (ExamStatus.CREATED, "Created"),
        (ExamStatus.PUBLISHED, "Published"),
        (ExamStatus.CANCELLED, "Cancelled"),
    ],
)
def test_response_serializes_each_exam_status(status, serialized):
    response = ExamResponse(
        id=1,
        name="20261201",
        exam_template_id=1,
        duration_minutes=25,
        available_from=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        available_until=datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc),
        status=status,
    )

    assert response.status is status
    assert response.model_dump(mode="json")["status"] == serialized


def test_response_round_trips_from_an_exam_orm_instance():
    exam = Exam(
        id=42,
        name="20261201 (2)",
        duration_minutes=20,
        available_from=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
        available_until=datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc),
        created_by_hr_user_id=3,
        status=ExamStatus.PUBLISHED,
    )

    response = ExamResponse.model_validate(exam)

    assert response.id == 42
    assert response.name == "20261201 (2)"
    assert response.exam_template_id is None
    assert response.duration_minutes == 20
    assert response.status is ExamStatus.PUBLISHED
    assert response.available_from == exam.available_from


def test_response_rejects_unknown_fields():
    with pytest.raises(ValidationError):
        ExamResponse(
            id=1,
            name="20261201",
            duration_minutes=25,
            available_from=datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc),
            available_until=datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc),
            status=ExamStatus.CREATED,
            created_by_hr_user_id=3,
        )


# --- Existing contract is untouched --------------------------------------


def test_existing_exam_create_response_is_unchanged():
    # The Issue #62 work must not widen this contract; the exact-shape
    # assertion in test_exam_name_and_relationships.py depends on it.
    response = ExamCreateResponse(id=1, name="20261120 (3)")

    assert response.model_dump() == {"id": 1, "name": "20261120 (3)"}
    assert set(ExamCreateResponse.model_fields) == {"id", "name"}


def test_exam_response_is_a_separate_schema_from_exam_create_response():
    assert ExamResponse is not ExamCreateResponse
    assert set(ExamResponse.model_fields) != set(ExamCreateResponse.model_fields)
