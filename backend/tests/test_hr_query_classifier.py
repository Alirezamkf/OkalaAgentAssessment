"""Deterministic tests for the Issue #44 HR query classifier.

The classifier is a pure function over Persian text. Every test here asserts
behaviour: given a query, exactly which outcome and category come back. Nothing
in this module contacts a database, an Agent Service, or an LLM, and the suite
proves that rather than assuming it.

Two structural checks are included where they carry real protection: the import
graph of the classifier module, and the parity of the Backend category enum
against the Agent Service Issue #43 source. Both read the code as data instead
of trusting a hand-copied list.
"""

import ast
from dataclasses import fields
from enum import Enum
from pathlib import Path
import socket

import pytest

from app.domain.reporting_category import ReportingCategory
from app.services.hr_query_classifier import (
    UNSUPPORTED_QUERY_MESSAGE,
    ClassificationOutcome,
    ClassificationResult,
    classify_hr_query,
    normalize_hr_query,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_REPORTING_SCHEMA = (
    REPO_ROOT / "agents" / "agent_service" / "app" / "schemas" / "hr_reporting.py"
)

COUNTS = ReportingCategory.ATTEMPT_COUNTS_BY_STATUS
SCORES = ReportingCategory.EXAM_SCORE_STATISTICS
EVENTS = ReportingCategory.ATTEMPTS_WITH_HIGHEST_EVENT_COUNT
RECORDING = ReportingCategory.RECORDING_COMPLETENESS


def category_of(query: str) -> ReportingCategory | None:
    """Return the selected category, or None when no category was selected."""

    return classify_hr_query(query).category


def outcome_of(query: str) -> ClassificationOutcome:
    """Return just the outcome of classifying one query."""

    return classify_hr_query(query).outcome


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def test_normalization_is_idempotent():
    query = "تعداد تلاش‌ها به تفکیک وضعیت"

    once = normalize_hr_query(query)

    assert normalize_hr_query(once) == once


def test_normalization_folds_zwnj_to_a_word_separator():
    with_zwnj = normalize_hr_query("گزارش‌های")
    with_space = normalize_hr_query("گزارش های")

    assert with_zwnj == with_space


def test_normalization_collapses_repeated_whitespace():
    assert normalize_hr_query("  تعداد   تلاش‌ها  ") == normalize_hr_query(
        "تعداد تلاش‌ها"
    )


def test_normalization_folds_arabic_letters_to_persian():
    assert normalize_hr_query("تفكيك") == normalize_hr_query("تفکیک")
    assert normalize_hr_query("وضعيت") == normalize_hr_query("وضعیت")


def test_normalization_maps_every_digit_script_to_ascii():
    persian = normalize_hr_query("۱۲۳")
    arabic = normalize_hr_query("١٢٣")
    latin = normalize_hr_query("123")

    assert persian == arabic == latin == "123"


def test_normalization_preserves_word_count_and_order():
    # Folding unifies character forms; it must not drop, merge, or reorder words.
    normalized = normalize_hr_query("میانگین نمره آزمون")

    assert normalized.split() == ["میانگین", "نمره", "ازمون"]


def test_normalization_folds_alef_with_madda():
    # "آ" and "ا" are typed interchangeably in practice, so both forms must fold
    # to the same comparison form. This is why "آزمون" folds to "ازمون".
    assert normalize_hr_query("آزمون") == normalize_hr_query("ازمون")


# ---------------------------------------------------------------------------
# One canonical query per category
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("تعداد تلاش‌ها به تفکیک وضعیت", COUNTS),
        ("میانگین، کمینه و بیشینه نمره یک آزمون", SCORES),
        ("تلاش‌های دارای بیشترین تعداد رخداد", EVENTS),
        ("تلاش‌های دارای ضبط ناقص", RECORDING),
    ],
)
def test_canonical_query_for_each_category(query, expected):
    result = classify_hr_query(query)

    assert result.outcome is ClassificationOutcome.SUPPORTED
    assert result.category is expected


# ---------------------------------------------------------------------------
# Alternative phrasings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "تعداد تلاش ها بر اساس وضعیت",
        "چند تلاش در هر وضعیت داریم؟",
        "آمار تلاش‌ها به تفکیک وضعیت",
        "تلاش‌ها بر حسب وضعیت",
        "تعداد تلاش‌ها در وضعیت مختلف",
    ],
)
def test_attempt_counts_alternative_phrasings(query):
    assert category_of(query) is COUNTS


@pytest.mark.parametrize(
    "query",
    [
        "میانگین نمرات این آزمون چقدر است؟",
        "حداقل و حداکثر نمره آزمون",
        "متوسط نمره امتحان",
        "آمار نمرات آزمون",
        "کمینه و بیشینه امتیاز آزمون",
    ],
)
def test_exam_score_alternative_phrasings(query):
    assert category_of(query) is SCORES


@pytest.mark.parametrize(
    "query",
    [
        "کدام تلاش بیشترین رخداد را دارد؟",
        "بالاترین تعداد رویداد",
        "بیشینه رخداد",
        "حداکثر رخداد ثبت‌شده",
    ],
)
def test_highest_event_count_alternative_phrasings(query):
    assert category_of(query) is EVENTS


@pytest.mark.parametrize(
    "query",
    [
        "کدام تلاش‌ها ضبط ناقص دارند؟",
        "ضبط ناقص",
        "فیلم ناقص",
        "ویدیو ناقص",
        "ویدئو ناقص",
        "ضبط ناتمام",
        "ضبط کامل نشده",
    ],
)
def test_recording_completeness_alternative_phrasings(query):
    assert category_of(query) is RECORDING


# ---------------------------------------------------------------------------
# Typing variants must not change the outcome
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "تعداد تلاش‌ها به تفکیک وضعیت",  # ZWNJ
        "تعداد تلاشها به تفکیک وضعیت",  # joined
        "تعداد تلاش ها به تفکیک وضعیت",  # spaced
        "  تعداد   تلاش‌ها  به  تفکیک  وضعیت  ",  # padded and doubled
        "تعداد تلاش‌های به تفکیک وضعیت",  # plural
    ],
)
def test_zwnj_and_spacing_variants_share_one_outcome(query):
    assert category_of(query) is COUNTS


@pytest.mark.parametrize(
    "query",
    [
        "تعداد تلاش‌ها به تفکیک وضعیت",  # Persian kaf and yeh
        "تعداد تلاش‌ها به تفكيك وضعيت",  # Arabic kaf and yeh
        "تعداد تلاش‌ها به تفکيك وضعیت",  # mixed
    ],
)
def test_arabic_letter_variants_share_one_outcome(query):
    assert category_of(query) is COUNTS


@pytest.mark.parametrize(
    "query",
    [
        "میانگین نمره آزمون 1",
        "میانگین نمره آزمون ۱",
        "میانگین نمره آزمون ١",
    ],
)
def test_digit_scripts_share_one_outcome(query):
    assert category_of(query) is SCORES


# ---------------------------------------------------------------------------
# Unsupported
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "آیا داوطلب تقلب کرده است؟",
        "کدام داوطلب مناسب‌تر است؟",
        "متن سؤال چیست؟",
        "کلید پاسخ را نشان بده",
        "پاسخ‌های داوطلب را مقایسه کن",
        "برای این شغل چه کسی را پیشنهاد می‌کنی؟",
        "تعداد تلاش‌ها",  # counting without a status-grouping signal
        "وضعیت آزمون",  # status without the attempts concept
        "نمره",  # a score word alone is not the statistics report
        "رخداد",  # an event word alone is not the highest-count report
        "ضبط",  # recording without an incompleteness marker
        "ضبط کامل",  # a complete recording is the opposite of this report
        "سلام",
    ],
)
def test_out_of_scope_queries_are_unsupported(query):
    result = classify_hr_query(query)

    assert result.outcome is ClassificationOutcome.UNSUPPORTED
    assert result.category is None


@pytest.mark.parametrize("query", ["", "   ", "\t\n", "\u200c", "\u200c \u200d"])
def test_empty_and_whitespace_only_input_is_unsupported(query):
    result = classify_hr_query(query)

    assert result.outcome is ClassificationOutcome.UNSUPPORTED
    assert result.category is None


# ---------------------------------------------------------------------------
# Ambiguous
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "میانگین نمره آزمون و بیشترین تعداد رخداد",
        "تعداد تلاش‌ها به تفکیک وضعیت و ضبط ناقص",
        "میانگین نمره آزمون و ضبط ناقص",
        "بیشترین رخداد و ضبط ناقص",
        "تعداد تلاش‌ها به تفکیک وضعیت، میانگین نمره آزمون و ضبط ناقص",
    ],
)
def test_queries_matching_several_categories_are_ambiguous(query):
    result = classify_hr_query(query)

    assert result.outcome is ClassificationOutcome.AMBIGUOUS
    assert result.category is None


def test_count_of_attempts_with_incomplete_recording_is_never_the_status_report():
    # The query contains the counting phrase of category 1, but it asks for the
    # recording report. It must not be assigned to category 1 merely because a
    # counting word appears.
    result = classify_hr_query("تعداد تلاش‌های دارای ضبط ناقص")

    assert result.category is not COUNTS
    assert result.outcome is ClassificationOutcome.SUPPORTED
    assert result.category is RECORDING


# ---------------------------------------------------------------------------
# Determinism and order independence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "تعداد تلاش‌ها به تفکیک وضعیت",
        "میانگین نمره آزمون",
        "بیشترین رخداد",
        "ضبط ناقص",
        "تعداد تلاش‌های دارای ضبط ناقص",
        "میانگین نمره آزمون و ضبط ناقص",
        "آیا داوطلب تقلب کرده است؟",
        "",
    ],
)
def test_repeated_classification_is_identical(query):
    results = [classify_hr_query(query) for _ in range(50)]

    assert len(set(results)) == 1


def test_outcome_does_not_depend_on_rule_order(monkeypatch):
    # Reversing the rule table must not change any outcome. This is the direct
    # proof that classification is decided by the match set, not by precedence.
    from app.services import hr_query_classifier as module

    queries = [
        "تعداد تلاش‌ها به تفکیک وضعیت",
        "میانگین نمره آزمون",
        "بیشترین رخداد",
        "ضبط ناقص",
        "میانگین نمره آزمون و ضبط ناقص",
        "آیا داوطلب تقلب کرده است؟",
    ]
    before = [classify_hr_query(query) for query in queries]

    reversed_groups = dict(reversed(list(module._CATEGORY_GROUPS.items())))
    monkeypatch.setattr(module, "_CATEGORY_GROUPS", reversed_groups)

    after = [classify_hr_query(query) for query in queries]

    assert after == before


# ---------------------------------------------------------------------------
# Result contract
# ---------------------------------------------------------------------------


def test_supported_result_carries_exactly_one_category():
    result = classify_hr_query("ضبط ناقص")

    assert isinstance(result.category, ReportingCategory)
    assert result.outcome is ClassificationOutcome.SUPPORTED


@pytest.mark.parametrize(
    "query",
    [
        "آیا داوطلب تقلب کرده است؟",  # unsupported
        "میانگین نمره آزمون و ضبط ناقص",  # ambiguous
    ],
)
def test_non_supported_results_never_carry_a_category(query):
    assert classify_hr_query(query).category is None


def test_result_does_not_retain_the_original_query():
    query = "تعداد تلاش‌ها به تفکیک وضعیت"
    result = classify_hr_query(query)

    field_names = {field.name for field in fields(result)}
    assert field_names == {"outcome", "category", "message"}

    for field in fields(result):
        assert query not in repr(getattr(result, field.name))


def test_result_does_not_retain_the_query_for_any_outcome():
    # The message field must not become a back door for the query text.
    for query in [
        "تعداد تلاش‌ها به تفکیک وضعیت",  # supported
        "آیا داوطلب تقلب کرده است؟",  # unsupported
        "میانگین نمره آزمون و ضبط ناقص",  # ambiguous
    ]:
        result = classify_hr_query(query)
        for field in fields(result):
            assert query not in repr(getattr(result, field.name))


# ---------------------------------------------------------------------------
# The unsupported message travels with the result
# ---------------------------------------------------------------------------


def test_unsupported_result_carries_the_exact_approved_message():
    result = classify_hr_query("آیا داوطلب تقلب کرده است؟")

    assert result.outcome is ClassificationOutcome.UNSUPPORTED
    assert result.category is None
    assert result.message == "خارج از گزارش\u200cهای پشتیبانی\u200cشده"
    assert result.message == UNSUPPORTED_QUERY_MESSAGE


def test_unsupported_message_on_the_result_uses_zwnj():
    message = classify_hr_query("سلام").message

    assert message is not None
    assert "\u200c" in message
    assert message != "خارج از گزارش های پشتیبانی شده"


@pytest.mark.parametrize("query", ["", "   ", "\u200c", "تعداد تلاش‌ها"])
def test_every_unsupported_path_carries_the_message(query):
    result = classify_hr_query(query)

    assert result.outcome is ClassificationOutcome.UNSUPPORTED
    assert result.message == UNSUPPORTED_QUERY_MESSAGE


def test_supported_result_carries_no_message():
    result = classify_hr_query("ضبط ناقص")

    assert result.outcome is ClassificationOutcome.SUPPORTED
    assert result.category is RECORDING
    assert result.message is None


def test_ambiguous_result_carries_no_message():
    result = classify_hr_query("میانگین نمره آزمون و ضبط ناقص")

    assert result.outcome is ClassificationOutcome.AMBIGUOUS
    assert result.category is None
    assert result.message is None


def test_supported_result_rejects_a_message():
    with pytest.raises(ValueError):
        ClassificationResult(
            ClassificationOutcome.SUPPORTED, COUNTS, UNSUPPORTED_QUERY_MESSAGE
        )


def test_ambiguous_result_rejects_a_message():
    with pytest.raises(ValueError):
        ClassificationResult(
            ClassificationOutcome.AMBIGUOUS, None, UNSUPPORTED_QUERY_MESSAGE
        )


@pytest.mark.parametrize("message", [None, "", "خارج از گزارش های پشتیبانی شده"])
def test_unsupported_result_rejects_anything_but_the_approved_message(message):
    # A plain-space variant is a different string and must not be accepted.
    with pytest.raises(ValueError):
        ClassificationResult(ClassificationOutcome.UNSUPPORTED, None, message)


# ---------------------------------------------------------------------------
# Field types: enums, not loose strings
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "outcome",
    [
        "supported",
        "unsupported",
        "ambiguous",
        "not-an-outcome",
        "",
        None,
        0,
        1,
        True,
        object(),
        ["supported"],
    ],
)
def test_outcome_must_be_a_classification_outcome(outcome):
    # ClassificationOutcome is a str-valued enum, so a raw "supported" compares
    # equal to the member. It must still be rejected: a value comparison is not
    # a type guarantee.
    with pytest.raises(ValueError):
        ClassificationResult(outcome)


@pytest.mark.parametrize(
    "category",
    [
        "attempt_counts_by_status",
        "exam_score_statistics",
        "recording_completeness",
        "not-a-category",
        "",
        0,
        object(),
        ["attempt_counts_by_status"],
    ],
)
def test_supported_result_rejects_a_category_that_is_not_the_enum(category):
    # Same reasoning as the outcome: the raw wire string is not the enum.
    with pytest.raises(ValueError):
        ClassificationResult(ClassificationOutcome.SUPPORTED, category)


def test_supported_result_rejects_a_category_from_another_enum():
    # A different enum member proves the check is on the type, not on the value.
    class OtherCategory(str, Enum):
        ATTEMPT_COUNTS_BY_STATUS = "attempt_counts_by_status"

    with pytest.raises(ValueError):
        ClassificationResult(
            ClassificationOutcome.SUPPORTED, OtherCategory.ATTEMPT_COUNTS_BY_STATUS
        )


@pytest.mark.parametrize(
    ("outcome", "category", "message"),
    [
        (ClassificationOutcome.SUPPORTED, COUNTS, None),
        (ClassificationOutcome.SUPPORTED, SCORES, None),
        (ClassificationOutcome.SUPPORTED, EVENTS, None),
        (ClassificationOutcome.SUPPORTED, RECORDING, None),
        (ClassificationOutcome.UNSUPPORTED, None, UNSUPPORTED_QUERY_MESSAGE),
        (ClassificationOutcome.AMBIGUOUS, None, None),
    ],
)
def test_every_valid_combination_still_constructs(outcome, category, message):
    result = ClassificationResult(outcome, category, message)

    assert result.outcome is outcome
    assert result.category is category
    assert result.message == message


def test_type_checks_do_not_change_what_the_classifier_returns():
    # The hardening is a constructor guard only: classification behaviour is
    # unchanged, and every result it produces is still valid.
    for query in [
        "تعداد تلاش‌ها به تفکیک وضعیت",
        "میانگین نمره آزمون",
        "بیشترین رخداد",
        "ضبط ناقص",
        "میانگین نمره آزمون و ضبط ناقص",
        "آیا داوطلب تقلب کرده است؟",
        "",
    ]:
        result = classify_hr_query(query)
        assert isinstance(result.outcome, ClassificationOutcome)
        if result.outcome is ClassificationOutcome.SUPPORTED:
            assert isinstance(result.category, ReportingCategory)


def test_supported_result_requires_a_category():
    with pytest.raises(ValueError):
        ClassificationResult(ClassificationOutcome.SUPPORTED)


@pytest.mark.parametrize(
    "outcome", [ClassificationOutcome.UNSUPPORTED, ClassificationOutcome.AMBIGUOUS]
)
def test_unsupported_and_ambiguous_results_reject_a_category(outcome):
    with pytest.raises(ValueError):
        ClassificationResult(outcome, COUNTS)


# ---------------------------------------------------------------------------
# Approved constants
# ---------------------------------------------------------------------------


def test_unsupported_message_is_the_exact_approved_literal():
    assert UNSUPPORTED_QUERY_MESSAGE == "خارج از گزارش\u200cهای پشتیبانی\u200cشده"


def test_unsupported_message_uses_zwnj_not_plain_spaces():
    # The approved literal carries two ZWNJ characters. A plain-space version is
    # a different string and must not be what the Backend announces.
    assert "\u200c" in UNSUPPORTED_QUERY_MESSAGE
    assert UNSUPPORTED_QUERY_MESSAGE != "خارج از گزارش های پشتیبانی شده"


def test_backend_enum_contains_exactly_the_four_approved_values():
    assert {category.value for category in ReportingCategory} == {
        "attempt_counts_by_status",
        "exam_score_statistics",
        "attempts_with_highest_event_count",
        "recording_completeness",
    }
    assert len(ReportingCategory) == 4


def test_classifier_never_returns_a_category_outside_the_approved_enum():
    approved = set(ReportingCategory)

    for query in [
        "تعداد تلاش‌ها به تفکیک وضعیت",
        "میانگین نمره آزمون",
        "بیشترین رخداد",
        "ضبط ناقص",
        "تعداد تلاش‌های دارای ضبط ناقص",
    ]:
        category = category_of(query)
        assert category is None or category in approved


# ---------------------------------------------------------------------------
# Parity with the Agent Service Issue #43 contract
# ---------------------------------------------------------------------------


def _agent_reporting_category_values() -> set[str]:
    """Read the Agent Service category values from its source, not a copy."""

    tree = ast.parse(AGENT_REPORTING_SCHEMA.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "ReportingCategory":
            values = set()
            for statement in node.body:
                if isinstance(statement, ast.Assign) and isinstance(
                    statement.value, ast.Constant
                ):
                    values.add(statement.value.value)
            return values
    raise AssertionError("ReportingCategory not found in the Agent Service schema")


def test_backend_category_values_match_the_agent_service_contract():
    if not AGENT_REPORTING_SCHEMA.is_file():
        pytest.skip(f"Agent Service schema not present at {AGENT_REPORTING_SCHEMA}")

    agent_values = _agent_reporting_category_values()
    backend_values = {category.value for category in ReportingCategory}

    # Compared by string value, never by Python enum identity: the two enums are
    # separate classes in separate deployments.
    assert backend_values == agent_values
    assert len(agent_values) == 4


# ---------------------------------------------------------------------------
# Import hygiene: no database, no transport, no model
# ---------------------------------------------------------------------------

FORBIDDEN_IMPORT_ROOTS = {
    "sqlalchemy",
    "psycopg",
    "psycopg2",
    "alembic",
    "httpx",
    "requests",
    "aiohttp",
    "urllib",
    "urllib3",
    "socket",
    "http",
    "openai",
    "anthropic",
    "google",
    "litellm",
    "fastapi",
    "starlette",
    "pydantic",
    "app.models",
    "app.database",
    "app.integrations",
    "app.api",
}


def _imported_roots(path: Path) -> set[str]:
    """Return every module root imported by one source file."""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                roots.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module)
    return roots


@pytest.mark.parametrize(
    "module_path",
    [
        Path(__file__).resolve().parents[1] / "app" / "services" / "hr_query_classifier.py",
        Path(__file__).resolve().parents[1] / "app" / "domain" / "reporting_category.py",
    ],
)
def test_module_imports_no_database_transport_or_model(module_path):
    imported = _imported_roots(module_path)

    offenders = {
        name
        for name in imported
        if any(
            name == forbidden or name.startswith(forbidden + ".")
            for forbidden in FORBIDDEN_IMPORT_ROOTS
        )
    }
    assert offenders == set()


def test_classifier_imports_only_the_domain_enum_and_the_standard_library():
    imported = _imported_roots(
        Path(__file__).resolve().parents[1] / "app" / "services" / "hr_query_classifier.py"
    )

    assert imported == {
        "__future__",
        "dataclasses",
        "enum",
        "re",
        "unicodedata",
        "app.domain.reporting_category",
    }


# ---------------------------------------------------------------------------
# No network at runtime
# ---------------------------------------------------------------------------


def test_classification_makes_no_network_call(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("classification must not open a socket")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)

    for query in [
        "تعداد تلاش‌ها به تفکیک وضعیت",
        "میانگین نمره آزمون",
        "بیشترین رخداد",
        "ضبط ناقص",
        "میانگین نمره آزمون و ضبط ناقص",
        "آیا داوطلب تقلب کرده است؟",
    ]:
        assert classify_hr_query(query).outcome in set(ClassificationOutcome)


def test_classification_needs_no_database_session():
    # The public signature takes the query and nothing else: no session, no
    # client, no settings. A caller cannot pass one in, so the classifier cannot
    # reach a database or a transport even by accident.
    import inspect

    signature = inspect.signature(classify_hr_query)

    assert list(signature.parameters) == ["query"]
    assert signature.parameters["query"].annotation in (str, "str")
