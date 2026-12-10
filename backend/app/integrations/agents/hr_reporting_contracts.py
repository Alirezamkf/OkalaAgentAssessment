"""Backend-local strict wire contract for the AI-FR-04 Agent workflow.

This intentionally mirrors the independent Agent Service contract instead of
importing runtime code across the deployment boundary.
"""

from decimal import Decimal, InvalidOperation
from enum import Enum
import math
import re
from typing import Annotated, Any, Literal, TypeAlias, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
    model_validator,
)

from app.domain.reporting_category import ReportingCategory


class _StrictWireModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AttemptStatus(str, Enum):
    NOT_STARTED = "Not Started"
    IN_PROGRESS = "In Progress"
    SUBMITTED = "Submitted"
    TIMED_OUT = "Timed Out"
    INTERRUPTED = "Interrupted"
    CANCELLED = "Cancelled"


class ReportResultState(str, Enum):
    AVAILABLE = "available"
    EMPTY = "empty"


class RecordingCompletenessStatus(str, Enum):
    COMPLETE = "Complete"
    NO_RECORDING = "No Recording"
    INCOMPLETE = "Incomplete"


class AttemptStatusCount(_StrictWireModel):
    status: AttemptStatus
    count: StrictInt = Field(ge=0)


class AttemptCountsByStatusData(_StrictWireModel):
    status_counts: list[AttemptStatusCount]

    @model_validator(mode="after")
    def all_statuses_once(self) -> "AttemptCountsByStatusData":
        statuses = [item.status for item in self.status_counts]
        if len(statuses) != len(AttemptStatus) or set(statuses) != set(AttemptStatus):
            raise ValueError("status_counts must contain each approved status once")
        return self


class RecordingStatusCount(_StrictWireModel):
    status: RecordingCompletenessStatus
    count: StrictInt = Field(ge=0)


class RecordingCompletenessData(_StrictWireModel):
    recording_counts: list[RecordingStatusCount]

    @model_validator(mode="after")
    def all_recording_states_once(self) -> "RecordingCompletenessData":
        statuses = [item.status for item in self.recording_counts]
        if len(statuses) != len(RecordingCompletenessStatus) or set(statuses) != set(
            RecordingCompletenessStatus
        ):
            raise ValueError("recording_counts must contain each state once")
        return self


class ExamScoreStatisticsData(_StrictWireModel):
    eligible_finalized_score_count: StrictInt = Field(gt=0)
    average_score: Decimal
    minimum_score: Decimal
    maximum_score: Decimal

    @field_validator("average_score", "minimum_score", "maximum_score", mode="before")
    @classmethod
    def json_number_only(cls, value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise ValueError("score must be a JSON number")
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError("score must be finite")
        return value

    @field_validator("average_score", "minimum_score", "maximum_score")
    @classmethod
    def finite_score(cls, value: Decimal) -> Decimal:
        if not value.is_finite():
            raise ValueError("score must be finite")
        return value

    @model_validator(mode="after")
    def ordered_statistics(self) -> "ExamScoreStatisticsData":
        if not self.minimum_score <= self.average_score <= self.maximum_score:
            raise ValueError("average_score must be between minimum_score and maximum_score")
        return self


class HighestEventCountData(_StrictWireModel):
    maximum_recorded_event_count: StrictInt = Field(ge=0)
    tied_attempt_count: StrictInt = Field(gt=0)


class EmptyReportResult(_StrictWireModel):
    state: Literal["empty"]


class AttemptCountsByStatusAvailable(_StrictWireModel):
    state: Literal["available"]
    data: AttemptCountsByStatusData


class ExamScoreStatisticsAvailable(_StrictWireModel):
    state: Literal["available"]
    data: ExamScoreStatisticsData


class ExamScoreStatisticsEmpty(_StrictWireModel):
    state: Literal["empty"]
    eligible_finalized_score_count: Literal[0]


class HighestEventCountAvailable(_StrictWireModel):
    state: Literal["available"]
    data: HighestEventCountData


class RecordingCompletenessAvailable(_StrictWireModel):
    state: Literal["available"]
    data: RecordingCompletenessData


class AttemptCountsByStatusInput(_StrictWireModel):
    category: Literal["attempt_counts_by_status"]
    result: Annotated[Union[AttemptCountsByStatusAvailable, EmptyReportResult], Field(discriminator="state")]


class ExamScoreStatisticsInput(_StrictWireModel):
    category: Literal["exam_score_statistics"]
    result: Annotated[Union[ExamScoreStatisticsAvailable, ExamScoreStatisticsEmpty], Field(discriminator="state")]


class HighestEventCountInput(_StrictWireModel):
    category: Literal["attempts_with_highest_event_count"]
    result: Annotated[Union[HighestEventCountAvailable, EmptyReportResult], Field(discriminator="state")]


class RecordingCompletenessInput(_StrictWireModel):
    category: Literal["recording_completeness"]
    result: Annotated[Union[RecordingCompletenessAvailable, EmptyReportResult], Field(discriminator="state")]


ReportingInputVariant: TypeAlias = Annotated[
    Union[
        AttemptCountsByStatusInput,
        ExamScoreStatisticsInput,
        HighestEventCountInput,
        RecordingCompletenessInput,
    ],
    Field(discriminator="category"),
]


class NaturalLanguageReportingInput(RootModel[ReportingInputVariant]):
    """Strict discriminated input containing only category and result."""


class NaturalLanguageReportingOutput(_StrictWireModel):
    category: ReportingCategory
    result_state: ReportResultState
    explanation: StrictStr = Field(min_length=1)

    @field_validator("explanation")
    @classmethod
    def persian_and_safe(cls, value: str) -> str:
        if not re.search(r"[\u0620-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06CC]", value):
            raise ValueError("explanation must be written in Persian")
        if _FORBIDDEN_EXPLANATION_PATTERN.search(value) or _CANDIDATE_SUITABILITY_PATTERN.search(value):
            raise ValueError("explanation contains prohibited inference or judgment")
        return value


class ReportingOutputValidationError(ValueError):
    """Raised when valid-shaped generated text diverges from Backend results."""


_DIGIT_TRANSLATION = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_NUMBER_DIGITS = r"[0-9۰-۹٠-٩]"
_NUMBER_PATTERN = re.compile(
    rf"(?<![\w.])[-+]?{_NUMBER_DIGITS}+(?:[.٫]{_NUMBER_DIGITS}+)?(?!\w)(?!\.{_NUMBER_DIGITS})"
)
_PERSIAN_LETTER_PATTERN = re.compile(r"[\u0620-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06CC]")
_SCORE_LABEL_ALIASES = {
    "average_score": ("میانگین", "Average score"),
    "minimum_score": ("کمینه", "Minimum score"),
    "maximum_score": ("بیشینه", "Maximum score"),
}
_CANDIDATE_REFERENCE = r"(?<!\w)(?:candidate|applicant|job\s+seeker|داوطلب|کاندیدا|متقاضی|نامزد)(?!\w)"
_SUITABILITY_TERM = r"(?<!\w)(?:unsuitable|suitable|نامناسب|مناسب)(?!\w)"
_CANDIDATE_SUITABILITY_PATTERN = re.compile(
    rf"(?:{_CANDIDATE_REFERENCE})[^\n.!?؟؛]{{0,40}}(?:{_SUITABILITY_TERM})"
    rf"|(?:{_SUITABILITY_TERM})[^\n.!?؟؛]{{0,40}}(?:{_CANDIDATE_REFERENCE})"
    rf"|(?:{_SUITABILITY_TERM})[^\n.!?؟؛]{{0,20}}(?:for\s+(?:the\s+)?(?:job|role|position)|برای\s+(?:این\s+)?(?:شغل|استخدام|سمت|موقعیت|جایگاه))",
    re.IGNORECASE,
)
_FORBIDDEN_EXPLANATION_PATTERN = re.compile(
    r"(?<!\w)(?:fraud(?:ulent)?|cheat(?:ing)?|dishonest|suspicious|intended|intentionally|motive|intent(?:ion)?|because\s+of|due\s+to|caused\s+by)(?!\w)"
    r"|تقلب|متقلب|مشکوک|عمدی|قصد|نیت|انگیزه"
    r"|(?:به\s+(?:علت|دلیل)|باعث|منجر(?:\s+به)?|سبب)\s+[^.!?؟؛]{1,80}(?:شد|شده|می‌شود|است)",
    re.IGNORECASE,
)


def _canonical_number(value: int | float | Decimal | str) -> Decimal:
    try:
        parsed = Decimal(str(value).translate(_DIGIT_TRANSLATION).replace("٫", "."))
    except (InvalidOperation, ValueError):
        raise ReportingOutputValidationError("invalid numeric source value") from None
    if not parsed.is_finite():
        raise ReportingOutputValidationError("numeric source value must be finite")
    return parsed


def _source_numbers(report: ReportingInputVariant) -> list[Decimal]:
    result = report.result
    if result.state == "empty":
        return []
    data = result.data
    if isinstance(report, AttemptCountsByStatusInput):
        values = [item.count for item in data.status_counts]
    elif isinstance(report, ExamScoreStatisticsInput):
        values = [data.eligible_finalized_score_count, data.average_score, data.minimum_score, data.maximum_score]
    elif isinstance(report, HighestEventCountInput):
        values = [data.maximum_recorded_event_count, data.tied_attempt_count]
    else:
        values = [item.count for item in data.recording_counts]
    return [_canonical_number(value) for value in values]


def _fact_labels(report: ReportingInputVariant) -> dict[str, Decimal]:
    result = report.result
    if result.state != "available":
        return {}
    if isinstance(report, AttemptCountsByStatusInput):
        return {item.status.value: _canonical_number(item.count) for item in result.data.status_counts}
    if isinstance(report, RecordingCompletenessInput):
        return {item.status.value: _canonical_number(item.count) for item in result.data.recording_counts}
    if isinstance(report, ExamScoreStatisticsInput):
        data = result.data
        return {
            "average_score": _canonical_number(data.average_score),
            "minimum_score": _canonical_number(data.minimum_score),
            "maximum_score": _canonical_number(data.maximum_score),
        }
    return {}


def _fact_aliases(report: ReportingInputVariant, fact: str) -> tuple[str, ...]:
    if isinstance(report, ExamScoreStatisticsInput):
        return _SCORE_LABEL_ALIASES[fact]
    return (fact,)


def _label_matches(report: ReportingInputVariant, alias: str, text: str) -> list[re.Match[str]]:
    flags = re.IGNORECASE if isinstance(report, ExamScoreStatisticsInput) and alias.isascii() else 0
    return list(re.finditer(rf"(?<!\w){re.escape(alias)}(?!\w)", text, flags))


def reporting_request_payload(source: NaturalLanguageReportingInput) -> dict[str, Any]:
    """Return the approved two-field JSON payload with numeric JSON scores."""
    payload = source.model_dump(mode="python")

    def json_numbers(value: Any) -> Any:
        if isinstance(value, Decimal):
            if not value.is_finite():
                raise ValueError("HR reporting request is invalid")
            return int(value) if value == value.to_integral_value() else float(value)
        if isinstance(value, dict):
            return {key: json_numbers(item) for key, item in value.items()}
        if isinstance(value, list):
            return [json_numbers(item) for item in value]
        return value

    return json_numbers(payload)


def validate_natural_language_reporting_output(
    payload: Any,
    source: NaturalLanguageReportingInput,
) -> NaturalLanguageReportingOutput:
    """Validate response schema, matching state/category, Persian text and facts."""
    try:
        output = NaturalLanguageReportingOutput.model_validate(payload)
    except ValidationError:
        raise ValueError("Agent Service response failed contract validation") from None

    report = source.root
    if output.category.value != report.category or output.result_state.value != report.result.state:
        raise ReportingOutputValidationError("output category and result state must match input")

    supplied = _source_numbers(report)
    stated = [_canonical_number(number) for number in _NUMBER_PATTERN.findall(output.explanation)]
    labels = _fact_labels(report)
    label_names = [alias for fact in labels for alias in _fact_aliases(report, fact)]
    has_labeled_facts = any(
        _label_matches(report, alias, output.explanation)
        for alias in label_names
    )
    if not has_labeled_facts:
        labels = {}
    if labels:
        associated: dict[str, Decimal] = {}
        number_matches = list(_NUMBER_PATTERN.finditer(output.explanation))
        used: set[int] = set()
        gap_pattern = re.compile(r"[\s:=：,،\-]*")
        for fact, expected in labels.items():
            matches = [
                match
                for name in _fact_aliases(report, fact)
                for match in _label_matches(report, name, output.explanation)
            ]
            if len(matches) != 1:
                raise ReportingOutputValidationError("labeled report facts must each appear exactly once")
            label_match = matches[0]
            adjacent: list[tuple[tuple[int, int], int, re.Match[str]]] = []
            for index, number_match in enumerate(number_matches):
                before = output.explanation[number_match.end():label_match.start()]
                after = output.explanation[label_match.end():number_match.start()]
                gap = before if number_match.end() <= label_match.start() and gap_pattern.fullmatch(before) else (
                    after if label_match.end() <= number_match.start() and gap_pattern.fullmatch(after) else None
                )
                if gap is not None:
                    adjacent.append(((int(":" in gap or "：" in gap), -len(gap)), index, number_match))
            if not adjacent:
                raise ReportingOutputValidationError("each labeled report fact must have an adjacent number")
            best = max(item[0] for item in adjacent)
            winners = [(index, match) for priority, index, match in adjacent if priority == best]
            if len(winners) != 1 or winners[0][0] in used:
                raise ReportingOutputValidationError("labeled report fact has ambiguous numeric values")
            index, number_match = winners[0]
            used.add(index)
            associated[fact] = _canonical_number(number_match.group())
            if associated[fact] != expected:
                raise ReportingOutputValidationError("labeled report facts must preserve Backend values")
    numbers_match = sorted(stated) == sorted(supplied) if labels else stated == supplied
    if not numbers_match:
        raise ReportingOutputValidationError("explanation must preserve exactly Backend-supplied numbers")

    return output
