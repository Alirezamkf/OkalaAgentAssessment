"""Deterministic classification of a Persian HR query into an AI-FR-04 category.

Scope
-----
This module answers exactly one question: *which of the four approved report
categories is this Persian query asking for?* It is a bounded query classifier,
not a conversational analytics feature.

It performs no database access, no report calculation, no Agent Service call,
and no LLM call. It never forwards the original query anywhere: the query is
read, folded, matched against local patterns, and discarded. The returned result
holds an outcome and, at most, one category value; it never carries the query
text.

Why deterministic matching
--------------------------
AI-FR-04 permits the model to phrase a sentence, not to choose a report. If
classification were delegated to a model, an unsupported question could be
answered as though it were one of the four approved reports. Explicit local
rules keep that decision auditable and repeatable.

Three outcomes
--------------
``supported``
    Exactly one category matched. The result carries that category.
``unsupported``
    No category matched. The result carries no category and the approved
    Persian message, so the caller can announce that the question is outside
    the supported reports without reaching for a constant of its own.
``ambiguous``
    More than one category matched. The result carries no category: the query
    honestly fits several approved reports, and silently picking one would
    invent an answer the PRD does not authorize.

Ambiguity is decided by set cardinality, never by precedence. There is no
ordered rule list and no first-match-wins path, because precedence is exactly
the mechanism by which a query that fits two categories gets assigned to one of
them without anyone noticing.

Normalization
-------------
Matching runs on a folded form of the query so that ordinary Persian typing
variation does not change the outcome: Unicode NFKC, Arabic letter variants
folded to their Persian forms, ZWNJ/ZWJ treated as word separators, tatweel and
bidi marks removed, Persian and Arabic digits mapped to ASCII, whitespace
collapsed, and Latin text casefolded. Folding is character-level only. There is
no stemming, no fuzzy matching, and no NLP library, so a folded query keeps its
meaning.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
import unicodedata

from app.domain.reporting_category import ReportingCategory

__all__ = [
    "ClassificationOutcome",
    "ClassificationResult",
    "UNSUPPORTED_QUERY_MESSAGE",
    "classify_hr_query",
    "normalize_hr_query",
]


# The approved Persian announcement for a question outside the four reports.
# AI-FR-04: such a question stays unanswered and the model invents no number or
# record. The two ZWNJ characters are part of the approved literal.
UNSUPPORTED_QUERY_MESSAGE = "خارج از گزارش‌های پشتیبانی‌شده"


class ClassificationOutcome(str, Enum):
    """The three possible classification outcomes."""

    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class ClassificationResult:
    """The outcome of classifying one query.

    ``category`` is set only for ``supported``. An ``unsupported`` or
    ``ambiguous`` result carries no category, and the invariant is enforced on
    construction so no caller can read a category that was never decided.

    ``message`` carries the approved Persian announcement for ``unsupported``
    and is ``None`` otherwise. A caller therefore never has to reach for a
    module constant to explain an unsupported query: the answer travels with the
    result it belongs to.
    """

    outcome: ClassificationOutcome
    category: ReportingCategory | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.outcome, ClassificationOutcome):
            raise ValueError("outcome must be a ClassificationOutcome")

        # The outcome and category are enums, not loose strings. ``str``-valued
        # enums compare equal to their values, so a raw "supported" would pass a
        # value comparison while carrying none of the type's guarantees. Both
        # fields are checked by type before any rule reads them.
        if self.outcome is ClassificationOutcome.SUPPORTED:
            if not isinstance(self.category, ReportingCategory):
                raise ValueError("a supported result requires exactly one category")
            if self.message is not None:
                raise ValueError("a supported result carries no message")
            return

        if self.category is not None:
            raise ValueError("only a supported result may carry a category")

        if self.outcome is ClassificationOutcome.UNSUPPORTED:
            if self.message != UNSUPPORTED_QUERY_MESSAGE:
                raise ValueError(
                    "an unsupported result must carry the approved message"
                )
            return

        if self.message is not None:
            raise ValueError("an ambiguous result carries no message")


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

# Arabic letter forms folded to the Persian letters used in the approved wording.
_LETTER_FOLD = str.maketrans(
    {
        "\u064a": "\u06cc",  # ARABIC YEH        -> FARSI YEH
        "\u0649": "\u06cc",  # ARABIC ALEF MAKSURA -> FARSI YEH
        "\u0643": "\u06a9",  # ARABIC KAF        -> KEHEH
        "\u0623": "\u0627",  # ALEF WITH HAMZA ABOVE -> ALEF
        "\u0625": "\u0627",  # ALEF WITH HAMZA BELOW -> ALEF
        "\u0622": "\u0627",  # ALEF WITH MADDA   -> ALEF
        "\u0671": "\u0627",  # ALEF WASLA        -> ALEF
        "\u0629": "\u0647",  # TEH MARBUTA       -> HEH
    }
)

# Persian and Arabic-Indic digits mapped to ASCII.
_DIGIT_FOLD = str.maketrans(
    "\u06f0\u06f1\u06f2\u06f3\u06f4\u06f5\u06f6\u06f7\u06f8\u06f9"
    "\u0660\u0661\u0662\u0663\u0664\u0665\u0666\u0667\u0668\u0669",
    "01234567890123456789",
)

# Joiners become word separators, so "گزارش‌های" and "گزارش های" fold alike.
_JOINERS = ("\u200c", "\u200d")  # ZERO WIDTH NON-JOINER, ZERO WIDTH JOINER

# Invisible and decorative marks are dropped outright.
_INVISIBLES = ("\u0640", "\u200e", "\u200f")  # TATWEEL, LRM, RLM


def _fold_characters(text: str) -> str:
    """Fold one string to its comparison form without changing its meaning."""

    folded = unicodedata.normalize("NFKC", text)
    folded = folded.translate(_LETTER_FOLD)
    folded = folded.translate(_DIGIT_FOLD)
    for joiner in _JOINERS:
        folded = folded.replace(joiner, " ")
    for invisible in _INVISIBLES:
        folded = folded.replace(invisible, "")
    return " ".join(folded.split())


def normalize_hr_query(text: str) -> str:
    """Return the folded comparison form of an HR query.

    The fold is character-level and reversible in meaning: it unifies typing
    variants and spacing, and nothing else.
    """

    return _fold_characters(text).casefold()


# ---------------------------------------------------------------------------
# Concept groups
# ---------------------------------------------------------------------------
#
# Each category is a tuple of groups. Every group must match (AND), and each
# group is a set of approved alternatives (OR). Patterns are written in ordinary
# Persian and folded through the same function as the query, so a pattern and a
# query can never disagree about character forms.
#
# Patterns carry a leading word boundary and no trailing one, so a stem also
# matches its plural and its ZWNJ-separated form ("رخداد", "رخدادها",
# "رخداد های").


def _group(*alternatives: str) -> re.Pattern[str]:
    """Compile one concept group from its approved alternatives.

    Alternatives are folded through ``normalize_hr_query``, the same function a
    query goes through, so a pattern and a query can never disagree about
    character forms or spacing.
    """

    folded = "|".join(normalize_hr_query(alternative) for alternative in alternatives)
    return re.compile(rf"(?<!\w)(?:{folded})")


# Category 1 needs the attempts concept *and* an explicit status-grouping
# signal. A bare counting word is not enough: "تعداد تلاش‌های دارای ضبط ناقص"
# counts attempts but asks for the recording report, not the status report.
_ATTEMPTS = _group("تلاش")

_STATUS_GROUPING = _group(
    "به تفکیک وضعیت",
    "بر اساس وضعیت",
    "بر حسب وضعیت",
    "بر مبنای وضعیت",
    "در هر وضعیت",
    "هر یک از وضعیت",
    "تفکیک وضعیت",
    "تقسیم بندی وضعیت",
    "وضعیت ها",
    "وضعیت مختلف",
)

# Category 2 needs a score concept, a statistics concept, and the exam the
# scores belong to; AI-FR-04 scopes the report to one exam.
_SCORE = _group("نمره", "نمرات", "امتیاز")
_SCORE_STATISTIC = _group(
    "میانگین",
    "متوسط",
    "کمینه",
    "حداقل",
    "بیشینه",
    "حداکثر",
    "آمار",
)
_EXAM = _group("آزمون", "امتحان")

# Category 3 needs a superlative and the event concept.
_SUPERLATIVE = _group("بیشترین", "بالاترین", "حداکثر", "بیشینه")
_EVENT = _group("رخداد", "رویداد")

# Category 4 needs the recording concept and an explicit incompleteness marker.
# A bare "کامل" is deliberately absent: a complete recording is the opposite of
# this report.
_RECORDING = _group("ضبط", "فیلم", "ویدیو", "ویدئو", "تصویربرداری", "رکورد")
_INCOMPLETE = _group(
    "ناقص",
    "ناتمام",
    "کامل نشده",
    "کامل نیست",
    "کامل نبوده",
    "نیمه کاره",
)


_CATEGORY_GROUPS: dict[ReportingCategory, tuple[re.Pattern[str], ...]] = {
    ReportingCategory.ATTEMPT_COUNTS_BY_STATUS: (_ATTEMPTS, _STATUS_GROUPING),
    ReportingCategory.EXAM_SCORE_STATISTICS: (_SCORE, _SCORE_STATISTIC, _EXAM),
    ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT: (_SUPERLATIVE, _EVENT),
    ReportingCategory.RECORDING_COMPLETENESS: (_RECORDING, _INCOMPLETE),
}


def _matching_categories(normalized: str) -> frozenset[ReportingCategory]:
    """Return every category whose groups all match the folded query."""

    return frozenset(
        category
        for category, groups in _CATEGORY_GROUPS.items()
        if all(group.search(normalized) for group in groups)
    )


def classify_hr_query(query: str) -> ClassificationResult:
    """Classify one Persian HR query into an AI-FR-04 reporting category.

    Returns ``supported`` with exactly one category, ``unsupported`` with the
    approved message available to the caller, or ``ambiguous`` with no category.
    Empty and whitespace-only input is unsupported rather than an error.

    The complete match set is computed before any result is returned, so the
    outcome depends only on which categories matched and never on the order in
    which rules were written.
    """

    matched = _matching_categories(normalize_hr_query(query))

    if len(matched) == 1:
        (category,) = matched
        return ClassificationResult(ClassificationOutcome.SUPPORTED, category)
    if not matched:
        return ClassificationResult(
            ClassificationOutcome.UNSUPPORTED, message=UNSUPPORTED_QUERY_MESSAGE
        )
    return ClassificationResult(ClassificationOutcome.AMBIGUOUS)
