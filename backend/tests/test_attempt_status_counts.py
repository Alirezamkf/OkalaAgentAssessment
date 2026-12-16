"""Focused tests for the Issue #45 attempt counts by status report.

The report is exercised against an in-memory SQLite table that mirrors
``assessment_attempts``, so the aggregate runs through real SQL and a real
``Session`` rather than a stub. No test contacts PostgreSQL, the Agent Service,
or an LLM; the PostgreSQL-specific properties live in
``test_attempt_status_counts_postgres``.

These tests carry the behavioural proof for the service. The PostgreSQL module is
gated on an operator-supplied disposable URL and skips in CI, so nothing here may
depend on it.
"""

import os

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder only when the environment
# has not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus  # noqa: E402
from app.services import attempt_status_counts as report  # noqa: E402
from app.services.attempt_status_counts import (  # noqa: E402
    AVAILABLE_STATE,
    AttemptStatusCount,
    AttemptStatusCounts,
    UnknownAttemptStatusError,
    build_attempt_status_count_query,
    load_attempt_status_counts,
)

APPROVED_VALUES = [member.value for member in AttemptStatus]
PRD_ORDER = [
    "Not Started",
    "In Progress",
    "Submitted",
    "Timed Out",
    "Interrupted",
    "Cancelled",
]

# Mirrors the assessment_attempts columns the report can see, plus the columns it
# must never return. The status CHECK stands in for the PostgreSQL VARCHAR +
# CHECK that ``native_enum=False`` produces.
DDL = """
CREATE TABLE assessment_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_id INTEGER NOT NULL,
    candidate_id INTEGER NOT NULL,
    exam_invitation_id INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'Not Started',
    official_score NUMERIC(10, 2),
    hr_decision VARCHAR(16) NOT NULL DEFAULT 'Unset',
    CONSTRAINT ck_assessment_attempts_status_allowed
        CHECK (status IN (%(values)s))
)
""" % {"values": ", ".join("'{}'".format(value) for value in APPROVED_VALUES)}


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(DDL)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _add(db: Session, status, *, attempt_id: int = 1, exam_id: int = 1,
         candidate_id: int = 1, score=None, decision="Unset") -> None:
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status, "
            " official_score, hr_decision) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status, "
            " :score, :decision)"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "invitation_id": attempt_id,
            "status": status.value if isinstance(status, AttemptStatus) else status,
            "score": score,
            "decision": decision,
        },
    )


def _seed(db: Session, statuses) -> None:
    for index, status in enumerate(statuses, start=1):
        _add(db, status, attempt_id=index)
    db.commit()


def _counts(result: AttemptStatusCounts) -> dict[str, int]:
    return {item.status.value: item.count for item in result.status_counts}


# ---------------------------------------------------------------------------
# Each status individually
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(AttemptStatus), ids=lambda s: s.name)
def test_each_status_is_counted_on_its_own(session, status):
    _seed(session, [status, status, status])

    result = load_attempt_status_counts(session)

    counts = _counts(result)
    assert counts[status.value] == 3
    # Every other status is present and zero.
    assert sum(counts.values()) == 3
    for other in AttemptStatus:
        if other is not status:
            assert counts[other.value] == 0


def test_each_status_is_counted_through_its_raw_stored_value(session):
    # The column is a VARCHAR, so the aggregate returns strings. Every approved
    # value must map back onto its enum member.
    for index, value in enumerate(APPROVED_VALUES, start=1):
        _add(session, value, attempt_id=index)
    session.commit()

    result = load_attempt_status_counts(session)

    assert _counts(result) == {value: 1 for value in APPROVED_VALUES}


# ---------------------------------------------------------------------------
# Mixed populations
# ---------------------------------------------------------------------------


def test_mixed_population_counts_each_status_correctly(session):
    _seed(
        session,
        [
            AttemptStatus.NOT_STARTED,
            AttemptStatus.NOT_STARTED,
            AttemptStatus.IN_PROGRESS,
            AttemptStatus.SUBMITTED,
            AttemptStatus.SUBMITTED,
            AttemptStatus.SUBMITTED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.INTERRUPTED,
            AttemptStatus.CANCELLED,
            AttemptStatus.CANCELLED,
        ],
    )

    result = load_attempt_status_counts(session)

    assert _counts(result) == {
        "Not Started": 2,
        "In Progress": 1,
        "Submitted": 3,
        "Timed Out": 1,
        "Interrupted": 1,
        "Cancelled": 2,
    }


def test_total_of_all_counts_equals_the_attempt_row_count(session):
    _seed(session, list(AttemptStatus) * 3)

    result = load_attempt_status_counts(session)

    total = session.execute(
        text("SELECT COUNT(*) FROM assessment_attempts")
    ).scalar_one()
    assert sum(_counts(result).values()) == total == 18


def test_counts_are_not_affected_by_other_columns(session):
    # Scores and decisions vary wildly; the report must ignore them entirely.
    _add(session, AttemptStatus.SUBMITTED, attempt_id=1, score="91.50",
         decision="Accepted")
    _add(session, AttemptStatus.SUBMITTED, attempt_id=2, score=None,
         decision="Unset")
    _add(session, AttemptStatus.SUBMITTED, attempt_id=3, score="0.00",
         decision="Rejected")
    session.commit()

    result = load_attempt_status_counts(session)

    assert _counts(result)["Submitted"] == 3


def test_counts_span_every_exam_and_candidate(session):
    # The report is global: no exam, candidate, or date filter narrows it.
    _add(session, AttemptStatus.SUBMITTED, attempt_id=1, exam_id=1, candidate_id=1)
    _add(session, AttemptStatus.SUBMITTED, attempt_id=2, exam_id=2, candidate_id=1)
    _add(session, AttemptStatus.SUBMITTED, attempt_id=3, exam_id=2, candidate_id=2)
    session.commit()

    result = load_attempt_status_counts(session)

    assert _counts(result)["Submitted"] == 3


# ---------------------------------------------------------------------------
# All six always present, in PRD order
# ---------------------------------------------------------------------------


def test_all_six_statuses_are_always_present(session):
    _seed(session, [AttemptStatus.SUBMITTED])

    result = load_attempt_status_counts(session)

    assert len(result.status_counts) == 6
    assert {item.status for item in result.status_counts} == set(AttemptStatus)


def test_statuses_are_reported_in_prd_order(session):
    # Seed out of order so a passing test cannot be an accident of insertion.
    _seed(
        session,
        [
            AttemptStatus.CANCELLED,
            AttemptStatus.NOT_STARTED,
            AttemptStatus.INTERRUPTED,
            AttemptStatus.SUBMITTED,
            AttemptStatus.TIMED_OUT,
            AttemptStatus.IN_PROGRESS,
        ],
    )

    result = load_attempt_status_counts(session)

    assert [item.status.value for item in result.status_counts] == PRD_ORDER


def test_prd_order_matches_the_enum_declaration_order():
    # The enum order is the PRD order; this pins it so a reordering of the enum
    # cannot silently reorder the report.
    assert [member.value for member in AttemptStatus] == PRD_ORDER


def test_zero_count_statuses_are_reported_not_omitted(session):
    _seed(session, [AttemptStatus.NOT_STARTED, AttemptStatus.CANCELLED])

    result = load_attempt_status_counts(session)

    counts = _counts(result)
    assert counts["In Progress"] == 0
    assert counts["Submitted"] == 0
    assert counts["Timed Out"] == 0
    assert counts["Interrupted"] == 0


# ---------------------------------------------------------------------------
# Empty data
# ---------------------------------------------------------------------------


def test_empty_table_returns_six_zeros(session):
    result = load_attempt_status_counts(session)

    assert result.state == AVAILABLE_STATE
    assert len(result.status_counts) == 6
    assert all(item.count == 0 for item in result.status_counts)
    assert [item.status.value for item in result.status_counts] == PRD_ORDER


def test_empty_table_is_available_and_never_empty(session):
    # An attempts table with no rows is a real answer of zero, not an absent
    # result. The report never claims ``empty``.
    result = load_attempt_status_counts(session)

    assert result.state == "available"
    assert result.state != "empty"


# ---------------------------------------------------------------------------
# Result contents
# ---------------------------------------------------------------------------


def test_result_exposes_only_status_and_count(session):
    _seed(session, [AttemptStatus.SUBMITTED])

    payload = load_attempt_status_counts(session).as_payload()

    assert set(payload) == {"status_counts"}
    for entry in payload["status_counts"]:
        assert set(entry) == {"status", "count"}


def test_payload_is_shape_compatible_with_the_issue_43_data_object(session):
    _seed(session, [AttemptStatus.SUBMITTED, AttemptStatus.SUBMITTED])

    payload = load_attempt_status_counts(session).as_payload()

    assert isinstance(payload["status_counts"], list)
    assert len(payload["status_counts"]) == 6
    for entry in payload["status_counts"]:
        assert isinstance(entry["status"], str)
        assert isinstance(entry["count"], int)
        assert not isinstance(entry["count"], bool)
        # The wire value is the PRD string, not the enum member name.
        assert entry["status"] in APPROVED_VALUES
    assert payload["status_counts"][2] == {"status": "Submitted", "count": 2}


def test_payload_carries_no_candidate_or_assessment_content(session):
    _add(session, AttemptStatus.SUBMITTED, attempt_id=1, candidate_id=77,
         score="88.00", decision="Accepted")
    session.commit()

    payload = load_attempt_status_counts(session).as_payload()

    rendered = repr(payload)
    for forbidden in ("candidate", "77", "88", "Accepted", "score", "exam"):
        assert forbidden not in rendered


def test_counts_are_integers_and_never_booleans(session):
    _seed(session, [AttemptStatus.SUBMITTED])

    result = load_attempt_status_counts(session)

    for item in result.status_counts:
        assert isinstance(item.count, int)
        assert not isinstance(item.count, bool)


def test_result_carries_no_extra_status_values(session):
    _seed(session, list(AttemptStatus))

    result = load_attempt_status_counts(session)

    reported = {item.status.value for item in result.status_counts}
    assert reported == set(APPROVED_VALUES)
    assert len(reported) == 6


# ---------------------------------------------------------------------------
# Query behaviour and data minimization
# ---------------------------------------------------------------------------


def test_query_projects_only_status_and_count():
    query = build_attempt_status_count_query()

    selected = {str(column) for column in query.selected_columns}
    assert selected == {"assessment_attempts.status", "count(*)"}


def test_query_has_no_filter():
    # The legacy global report omits an exam selector.
    query = build_attempt_status_count_query()

    assert not query.whereclause


def test_query_can_be_scoped_to_the_selected_exam():
    query = build_attempt_status_count_query(exam_id=125)

    assert str(query.whereclause) == "assessment_attempts.exam_id = :exam_id_1"
    assert query.compile().params == {"exam_id_1": 125}


def test_query_groups_by_status():
    query = build_attempt_status_count_query()

    assert [str(clause) for clause in query._group_by_clauses] == [
        "assessment_attempts.status"
    ]


def test_loader_never_loads_attempt_entities(session):
    # A projection query returns rows, not ORM objects; a mapped instance would
    # mean the whole attempt row had been materialized.
    _seed(session, [AttemptStatus.SUBMITTED])

    rows = session.execute(build_attempt_status_count_query()).all()

    assert rows
    for row in rows:
        assert not hasattr(row, "__table__")


# ---------------------------------------------------------------------------
# Result invariants
# ---------------------------------------------------------------------------


def test_result_rejects_a_partial_status_set():
    with pytest.raises(ValueError):
        AttemptStatusCounts(
            state=AVAILABLE_STATE,
            status_counts=(AttemptStatusCount(AttemptStatus.SUBMITTED, 1),),
        )


def test_result_rejects_a_duplicated_status():
    entries = tuple(
        AttemptStatusCount(AttemptStatus.SUBMITTED, 1) for _ in AttemptStatus
    )
    with pytest.raises(ValueError):
        AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=entries)


def test_result_rejects_out_of_order_statuses():
    entries = tuple(
        AttemptStatusCount(status, 0) for status in reversed(list(AttemptStatus))
    )
    with pytest.raises(ValueError):
        AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=entries)


def test_result_rejects_an_empty_state():
    entries = tuple(AttemptStatusCount(status, 0) for status in AttemptStatus)
    with pytest.raises(ValueError):
        AttemptStatusCounts(state="empty", status_counts=entries)


def test_result_rejects_a_list_of_valid_counts():
    # A list would let a caller mutate the report after construction, so it is
    # rejected rather than silently converted to a tuple.
    entries = [AttemptStatusCount(status, 0) for status in AttemptStatus]

    with pytest.raises(ValueError, match="must be a tuple"):
        AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=entries)


def test_result_rejects_a_tuple_holding_a_foreign_element():
    entries = list(AttemptStatusCount(status, 0) for status in AttemptStatus)
    entries[3] = (AttemptStatus.TIMED_OUT, 0)

    with pytest.raises(ValueError, match="only AttemptStatusCount"):
        AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=tuple(entries))


@pytest.mark.parametrize(
    "foreign",
    [None, "Submitted", 0, {"status": "Submitted", "count": 0}],
    ids=["None", "str", "int", "dict"],
)
def test_result_rejects_any_non_count_element(foreign):
    entries = [AttemptStatusCount(status, 0) for status in AttemptStatus]
    entries[0] = foreign

    with pytest.raises(ValueError, match="only AttemptStatusCount"):
        AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=tuple(entries))


def test_result_accepts_a_valid_tuple():
    entries = tuple(AttemptStatusCount(status, 0) for status in AttemptStatus)

    result = AttemptStatusCounts(state=AVAILABLE_STATE, status_counts=entries)

    assert result.status_counts is entries
    assert isinstance(result.status_counts, tuple)
    assert len(result.status_counts) == 6


def test_loader_returns_a_six_entry_immutable_result(session):
    _seed(session, [AttemptStatus.SUBMITTED, AttemptStatus.CANCELLED])

    result = load_attempt_status_counts(session)

    assert isinstance(result.status_counts, tuple)
    assert len(result.status_counts) == 6
    assert all(isinstance(item, AttemptStatusCount) for item in result.status_counts)
    assert [item.status.value for item in result.status_counts] == PRD_ORDER
    assert _counts(result)["Submitted"] == 1
    assert _counts(result)["Cancelled"] == 1
    # Frozen dataclass plus a tuple: the report cannot be rewritten in place.
    with pytest.raises(Exception):
        result.status_counts = ()
    with pytest.raises(AttributeError):
        result.status_counts[0].count = 99


@pytest.mark.parametrize("count", [-1, 1.0, "1", None, True])
def test_count_rejects_a_non_integer_or_negative_value(count):
    with pytest.raises(ValueError):
        AttemptStatusCount(AttemptStatus.SUBMITTED, count)


@pytest.mark.parametrize("status", ["Submitted", "submitted", None, 1])
def test_count_rejects_a_status_that_is_not_the_enum(status):
    with pytest.raises(ValueError):
        AttemptStatusCount(status, 1)


def test_result_is_frozen(session):
    result = load_attempt_status_counts(session)

    with pytest.raises(Exception):
        result.state = "empty"


# ---------------------------------------------------------------------------
# Unapproved stored values
# ---------------------------------------------------------------------------


def test_unapproved_stored_status_is_rejected_not_skipped(session):
    # The CHECK constraint blocks this in a well-formed database, so bypass it
    # to prove the loader refuses a value it cannot map instead of dropping it
    # and silently understating the report.
    session.execute(text("PRAGMA ignore_check_constraints = ON"))
    session.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status) "
            "VALUES (1, 1, 1, 1, 'Abandoned')"
        )
    )
    session.commit()

    with pytest.raises(UnknownAttemptStatusError):
        load_attempt_status_counts(session)


def test_unknown_status_error_does_not_carry_the_stored_value():
    error = UnknownAttemptStatusError()

    assert "Abandoned" not in str(error)
    assert error.code == "attempt_status_unknown"


class _RaisingResult:
    """Stand-in for a ``Result`` whose row processing failed."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def all(self):
        raise self._error


class _RaisingSession:
    """Stand-in for a ``Session`` whose ``execute`` fails in a chosen way."""

    def __init__(self, error: BaseException) -> None:
        self._error = error

    def execute(self, *args, **kwargs):
        return _RaisingResult(self._error)


@pytest.mark.parametrize(
    "error",
    [KeyError("boom"), IndexError("boom"), ValueError("boom")],
    ids=["KeyError", "IndexError", "ValueError"],
)
def test_unrelated_lookup_subclasses_propagate_unchanged(error):
    # ``KeyError`` and ``IndexError`` are ``LookupError`` subclasses. Only the
    # exact built-in ``LookupError`` that SQLAlchemy raises for an unapproved
    # enum value may become ``UnknownAttemptStatusError``; anything else is a
    # genuine failure and must not be mislabelled as a bad stored status.
    with pytest.raises(type(error)):
        load_attempt_status_counts(_RaisingSession(error))


def test_a_database_failure_propagates_unchanged():
    from sqlalchemy.exc import OperationalError

    error = OperationalError("SELECT 1", {}, Exception("connection lost"))

    with pytest.raises(OperationalError):
        load_attempt_status_counts(_RaisingSession(error))


def test_the_exact_enum_lookup_error_becomes_the_typed_error():
    with pytest.raises(UnknownAttemptStatusError):
        load_attempt_status_counts(_RaisingSession(LookupError("bad enum value")))


# ---------------------------------------------------------------------------
# Import hygiene: no Agent, LLM, HTTP, or classifier dependency
# ---------------------------------------------------------------------------


def _imported_roots(module) -> set[str]:
    import ast
    from pathlib import Path

    source = Path(module.__file__).read_text(encoding="utf-8")
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    return roots


def test_service_does_not_import_agent_llm_or_http_modules():
    roots = _imported_roots(report)

    for forbidden in ("httpx", "requests", "openai", "anthropic", "aiohttp"):
        assert forbidden not in roots
    assert "agents" not in roots


def test_service_does_not_import_the_classifier_or_the_agent_contracts():
    import ast
    from pathlib import Path

    source = Path(report.__file__).read_text(encoding="utf-8")
    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)

    assert not any("hr_query_classifier" in name for name in imported)
    assert not any("integrations" in name for name in imported)


def test_public_surface_is_exported():
    for name in (
        "AttemptStatusCounts",
        "AttemptStatusCount",
        "load_attempt_status_counts",
        "build_attempt_status_count_query",
        "UnknownAttemptStatusError",
        "AVAILABLE_STATE",
    ):
        assert name in report.__all__


def test_loader_does_not_call_an_agent_or_network(session, monkeypatch):
    import socket

    def _explode(*args, **kwargs):
        raise AssertionError("the report must not open a network connection")

    monkeypatch.setattr(socket, "socket", _explode)
    monkeypatch.setattr(socket, "create_connection", _explode)

    _seed(session, [AttemptStatus.SUBMITTED])

    assert _counts(load_attempt_status_counts(session))["Submitted"] == 1
