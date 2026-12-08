"""Prompt construction for Backend-calculated HR reporting explanations."""

from decimal import Decimal
from enum import Enum
import json
from typing import Any

from app.schemas.hr_reporting import (
    EMPTY_REPORT_EXPLANATION,
    NaturalLanguageReportingInput,
    NaturalLanguageReportingOutput,
    ReportingCategory,
)


_CATEGORY_GUIDANCE = {
    ReportingCategory.ATTEMPT_COUNTS_BY_STATUS: (
        "Explain the supplied count for each attempt status. Keep all six status "
        "names and their counts distinct, including zero counts."
    ),
    ReportingCategory.EXAM_SCORE_STATISTICS: (
        "Explain only the supplied finalized-score count, average, minimum, "
        "and maximum. Do not infer anything about excluded attempts."
    ),
    ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT: (
        "Explain only the supplied maximum recorded-event count and tie count. "
        "Do not identify or invent any attempt or person."
    ),
    ReportingCategory.RECORDING_COMPLETENESS: (
        "Explain the supplied counts for Complete, No Recording, and Incomplete "
        "as separate states. Never combine or conflate these states."
    ),
}


def _compact_json(value: Any) -> str:
    """Serialize validated schema values while retaining Decimal as a JSON number."""

    if isinstance(value, Enum):
        return _compact_json(value.value)
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return "{" + ",".join(
            f"{json.dumps(str(key), ensure_ascii=False)}:{_compact_json(item)}"
            for key, item in value.items()
        ) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_compact_json(item) for item in value) + "]"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def build_hr_reporting_prompt(source: NaturalLanguageReportingInput) -> str:
    """Build a bounded Persian explanation prompt from validated Backend data."""

    report = source.root
    category = ReportingCategory(report.category)
    supplied_result = _compact_json(report.model_dump(mode="python"))
    output_schema = json.dumps(
        NaturalLanguageReportingOutput.model_json_schema(),
        ensure_ascii=False,
        separators=(",", ":"),
    )
    empty_guidance = (
        "For an empty result, set explanation exactly to "
        f'"{EMPTY_REPORT_EXPLANATION}" '
        "and add no numerical value."
    )

    return (
        "You write one concise Persian explanation for a supported Okala HR "
        "report. The Backend has already selected the report category and "
        "calculated every result. You only explain those supplied facts.\n"
        "Do not calculate, recalculate, estimate, or alter Backend-supplied "
        "facts. Preserve all supplied numbers and status labels exactly. Do "
        "not rank beyond supplied data, add, omit, change, or reformat any "
        "supplied number. Do not invent records, "
        "identities, causes, intent, cheating, candidate ability, suitability, "
        "or recruitment recommendations. Do not request or infer the original "
        "HR query or any other data.\n"
        f"Category instructions: {_CATEGORY_GUIDANCE[category]}\n"
        f"{empty_guidance}\n"
        "Return only a JSON object matching this response schema; no markdown "
        "or text outside the object:\n"
        f"{output_schema}\n"
        "Backend-calculated input (the only source of facts):\n"
        f"{supplied_result}"
    )
