import json
from decimal import Decimal

import pytest

from app.prompts.hr_reporting import build_hr_reporting_prompt
from app.schemas.hr_reporting import NaturalLanguageReportingInput


def report_payload(category: str, *, empty: bool = False) -> dict[str, object]:
    if empty:
        result: dict[str, object] = {"state": "empty"}
        if category == "exam_score_statistics":
            result["eligible_finalized_score_count"] = 0
        return {"category": category, "result": result}

    data_by_category: dict[str, dict[str, object]] = {
        "attempt_counts_by_status": {
            "status_counts": [
                {"status": status, "count": count}
                for status, count in zip(
                    (
                        "Not Started",
                        "In Progress",
                        "Submitted",
                        "Timed Out",
                        "Interrupted",
                        "Cancelled",
                    ),
                    range(6),
                    strict=True,
                )
            ]
        },
        "exam_score_statistics": {
            "eligible_finalized_score_count": 4,
            "average_score": 12.5,
            "minimum_score": 10,
            "maximum_score": 15,
        },
        "attempts_with_highest_event_count": {
            "maximum_recorded_event_count": 7,
            "tied_attempt_count": 2,
        },
        "recording_completeness": {
            "recording_counts": [
                {"status": status, "count": count}
                for status, count in (
                    ("Complete", 3),
                    ("No Recording", 0),
                    ("Incomplete", 2),
                )
            ]
        },
    }
    return {
        "category": category,
        "result": {"state": "available", "data": data_by_category[category]},
    }


@pytest.mark.parametrize(
    "category",
    [
        "attempt_counts_by_status",
        "exam_score_statistics",
        "attempts_with_highest_event_count",
        "recording_completeness",
    ],
)
def test_prompt_contains_only_the_validated_backend_result(category: str) -> None:
    source = NaturalLanguageReportingInput.model_validate(report_payload(category))

    prompt = build_hr_reporting_prompt(source)

    marker = "Backend-calculated input (the only source of facts):\n"
    supplied = json.loads(
        prompt.split(marker, maxsplit=1)[1], parse_float=Decimal
    )
    assert supplied["category"] == category
    assert supplied["result"]["state"] == "available"
    assert set(supplied) == {"category", "result"}
    assert "Return only a JSON object matching this response schema" in prompt
    assert "Do not calculate, recalculate, estimate" in prompt
    assert "Do not invent records" in prompt
    assert "private-original-query-sentinel" not in prompt
    for prohibited_field in (
        "candidate_id",
        "attempt_id",
        "question_text",
        "answer_key",
        "recording_path",
    ):
        assert prohibited_field not in prompt


@pytest.mark.parametrize(
    "category",
    [
        "attempt_counts_by_status",
        "exam_score_statistics",
        "attempts_with_highest_event_count",
        "recording_completeness",
    ],
)
def test_empty_prompt_requires_fixed_honest_no_data_explanation(category: str) -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload(category, empty=True)
    )

    prompt = build_hr_reporting_prompt(source)

    assert '"state":"empty"' in prompt
    assert "For an empty result" in prompt
    assert "برای این گزارش نتیجه‌ای در دسترس نیست." in prompt
    assert "add no numerical value" in prompt


def test_category_specific_prompt_keeps_recording_states_distinct() -> None:
    source = NaturalLanguageReportingInput.model_validate(
        report_payload("recording_completeness")
    )

    prompt = build_hr_reporting_prompt(source)

    assert "Complete, No Recording, and Incomplete" in prompt
    assert "Never combine or conflate these states" in prompt
