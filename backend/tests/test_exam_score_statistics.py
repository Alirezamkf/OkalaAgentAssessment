"""Focused tests for the Issue #46 exam score statistics report.

The report is exercised against an in-memory SQLite table that mirrors
``assessment_attempts``, so the aggregate runs through real SQL and a real
``Session`` rather than a stub. No test contacts PostgreSQL, the Agent Service,
or an LLM; the PostgreSQL-specific properties live in
``test_exam_score_statistics_postgres``.

These tests carry the behavioural proof for the service. The PostgreSQL module is
gated on an operator-supplied disposable URL and skips in CI, so nothing here may
depend on it.
"""

import os
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# Backend settings require DATABASE_URL at import time. These tests never use the
# configured database, so provide an inert placeholder only when the environment
# has not already supplied one.
os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.models.assessment_attempt import AttemptStatus  # noqa: E402
from app.services import exam_score_statistics as report  # noqa: E402
from app.services.exam_score_statistics import (  # noqa: E402
    AVAILABLE_STATE,
    ELIGIBLE_STATUSES,
    EMPTY_STATE,
    ExamScoreStatistics,
    build_exam_score_statistics_query,
    load_exam_score_statistics,
    load_exam_template_score_statistics,
)

APPROVED_VALUES = [member.value for member in AttemptStatus]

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
    max_score NUMERIC(10, 2),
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


def _add(
    db: Session,
    status,
    *,
    attempt_id: int,
    exam_id: int = 1,
    score=None,
    max_score=None,
    candidate_id: int = 1,
) -> None:
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status, "
            " official_score, max_score) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status, "
            " :score, :max_score)"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "invitation_id": attempt_id,
            "status": status.value if isinstance(status, AttemptStatus) else status,
            "score": None if score is None else str(score),
            "max_score": None if max_score is None else str(max_score),
        },
    )


def _seed(db: Session, rows) -> None:
    for index, (status, score) in enumerate(rows, start=1):
        _add(db, status, attempt_id=index, score=score)
    db.commit()


def _dec(value: str) -> Decimal:
    return Decimal(value)


# ---------------------------------------------------------------------------
# Average, minimum, maximum
# ---------------------------------------------------------------------------


def test_multiple_scores_produce_correct_statistics(session):
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.SUBMITTED, "15.00"),
            (AttemptStatus.SUBMITTED, "20.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.state == AVAILABLE_STATE
    assert result.eligible_finalized_score_count == 3
    assert result.minimum_score == _dec("10.00")
    assert result.maximum_score == _dec("20.00")
    assert result.average_score == _dec("15.00")


def test_template_statistics_aggregate_all_eligible_scores_across_its_exams():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE exams (id INTEGER PRIMARY KEY, exam_template_id INTEGER NOT NULL)"
        )
        connection.exec_driver_sql(DDL)
        connection.exec_driver_sql(
            "INSERT INTO exams (id, exam_template_id) VALUES (1, 10), (2, 10), (3, 20)"
        )
    with Session(engine) as db:
        _add(db, AttemptStatus.SUBMITTED, attempt_id=1, exam_id=1, score="10")
        _add(db, AttemptStatus.TIMED_OUT, attempt_id=2, exam_id=2, score="20")
        _add(db, AttemptStatus.INTERRUPTED, attempt_id=3, exam_id=2, score=None)
        _add(db, AttemptStatus.CANCELLED, attempt_id=4, exam_id=2, score="99")
        _add(db, AttemptStatus.SUBMITTED, attempt_id=5, exam_id=3, score="90")
        db.commit()

        result = load_exam_template_score_statistics(db, 10)

    assert result.state == AVAILABLE_STATE
    assert result.eligible_finalized_score_count == 2
    assert result.average_score == _dec("15")
    assert result.minimum_score == _dec("10")
    assert result.maximum_score == _dec("20")
    engine.dispose()


def test_average_is_not_rounded_or_quantized(session):
    # 10 + 11 + 11 = 32 over 3 attempts is 10.666..., which must not be rounded to
    # two decimal places. SQLite has no decimal type and its AVG returns a float,
    # so the exact repeating precision is a PostgreSQL property proven in
    # test_exam_score_statistics_postgres; here the guarantee is that the value
    # survives as a Decimal and is not quantized to the column scale.
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.SUBMITTED, "11.00"),
            (AttemptStatus.SUBMITTED, "11.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert isinstance(result.average_score, Decimal)
    # Unrounded: the two-decimal value a rounding rule would produce is rejected.
    assert result.average_score != _dec("10.67")
    assert result.average_score != _dec("10.66")
    # Within the driver's float width of the true value.
    assert abs(result.average_score - _dec("32") / _dec("3")) < _dec("0.000000001")


def test_float_aggregate_is_converted_through_its_string_form(session):
    # SQLite hands back a float for AVG. Converting via ``Decimal(float)`` would
    # bake in the binary representation error, so the loader converts through the
    # string form. A value with an exact two-decimal representation must therefore
    # come back exactly, not as 12.499999999999998.
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.SUBMITTED, "15.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.average_score == _dec("12.50")
    assert str(result.average_score) == "12.5"


def test_single_eligible_score_has_equal_statistics(session):
    _seed(session, [(AttemptStatus.SUBMITTED, "12.50")])

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("12.50")
    assert result.minimum_score == _dec("12.50")
    assert result.maximum_score == _dec("12.50")


def test_zero_score_is_a_real_score_not_a_missing_one(session):
    # FR-25 allows a genuine score of zero. It must count and must not be
    # confused with a NULL stored score.
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "0.00"),
            (AttemptStatus.SUBMITTED, "20.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 2
    assert result.minimum_score == _dec("0.00")
    assert result.average_score == _dec("10.00")


def test_statistics_are_decimals_never_floats(session):
    _seed(session, [(AttemptStatus.SUBMITTED, "13.25")])

    result = load_exam_score_statistics(session, 1)

    for value in (
        result.average_score,
        result.minimum_score,
        result.maximum_score,
    ):
        assert isinstance(value, Decimal)
        assert not isinstance(value, float)


# ---------------------------------------------------------------------------
# Eligible statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(ELIGIBLE_STATUSES), ids=lambda s: s.name)
def test_each_eligible_status_is_included(session, status):
    _seed(session, [(status, "14.00")])

    result = load_exam_score_statistics(session, 1)

    assert result.state == AVAILABLE_STATE
    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("14.00")


def test_eligible_statuses_are_exactly_the_three_terminal_ones(session):
    # AI-FR-04 excludes cancelled and not started; FR-28 states the score is
    # empty for Not Started, In Progress, and Cancelled. The remainder is these
    # three, and the tuple order is fixed so it cannot drift silently.
    assert ELIGIBLE_STATUSES == (
        AttemptStatus.SUBMITTED,
        AttemptStatus.TIMED_OUT,
        AttemptStatus.INTERRUPTED,
    )


def test_all_three_eligible_statuses_combine(session):
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.TIMED_OUT, "20.00"),
            (AttemptStatus.INTERRUPTED, "30.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 3
    assert result.minimum_score == _dec("10.00")
    assert result.maximum_score == _dec("30.00")
    assert result.average_score == _dec("20.00")


# ---------------------------------------------------------------------------
# Excluded statuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [AttemptStatus.NOT_STARTED, AttemptStatus.IN_PROGRESS, AttemptStatus.CANCELLED],
    ids=lambda s: s.name,
)
def test_each_excluded_status_is_excluded(session, status):
    _seed(session, [(status, "18.00")])

    result = load_exam_score_statistics(session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0
    assert result.average_score is None


def test_cancelled_attempt_with_a_score_is_excluded(session):
    # FR-25: HR has no say in the score of a cancelled attempt, and FR-28 says
    # its total score is empty. A stray stored value must not be counted.
    _seed(
        session,
        [
            (AttemptStatus.CANCELLED, "20.00"),
            (AttemptStatus.SUBMITTED, "10.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("10.00")
    assert result.maximum_score == _dec("10.00")


def test_in_progress_attempt_is_never_treated_as_zero(session):
    # An in-progress attempt has no final score yet. Counting it as zero would
    # drag the average down and misstate the exam.
    _seed(
        session,
        [
            (AttemptStatus.IN_PROGRESS, None),
            (AttemptStatus.SUBMITTED, "20.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("20.00")
    assert result.minimum_score == _dec("20.00")


# ---------------------------------------------------------------------------
# NULL scores
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", list(ELIGIBLE_STATUSES), ids=lambda s: s.name)
def test_null_score_on_an_eligible_status_is_excluded(session, status):
    _seed(
        session,
        [
            (status, None),
            (AttemptStatus.SUBMITTED, "16.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("16.00")


def test_null_score_is_never_converted_to_zero(session):
    # If NULL were coerced to 0 the average would be 5.00 and the minimum 0.00.
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, None),
            (AttemptStatus.SUBMITTED, "10.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("10.00")
    assert result.minimum_score == _dec("10.00")
    assert result.minimum_score != _dec("0.00")


def test_only_null_scores_returns_empty(session):
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, None),
            (AttemptStatus.TIMED_OUT, None),
            (AttemptStatus.INTERRUPTED, None),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0


# ---------------------------------------------------------------------------
# Exam scoping
# ---------------------------------------------------------------------------


def test_attempts_from_another_exam_are_excluded(session):
    _add(session, AttemptStatus.SUBMITTED, attempt_id=1, exam_id=1, score="10.00")
    _add(session, AttemptStatus.SUBMITTED, attempt_id=2, exam_id=2, score="99.00")
    _add(session, AttemptStatus.SUBMITTED, attempt_id=3, exam_id=2, score="98.00")
    session.commit()

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 1
    assert result.average_score == _dec("10.00")
    assert result.maximum_score == _dec("10.00")


def test_an_exam_with_no_attempts_returns_empty(session):
    _add(session, AttemptStatus.SUBMITTED, attempt_id=1, exam_id=2, score="10.00")
    session.commit()

    result = load_exam_score_statistics(session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0


def test_an_exam_with_only_excluded_statuses_returns_empty(session):
    _seed(
        session,
        [
            (AttemptStatus.NOT_STARTED, None),
            (AttemptStatus.IN_PROGRESS, None),
            (AttemptStatus.CANCELLED, "20.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0


def test_a_nonexistent_exam_returns_the_same_empty_result(session):
    result = load_exam_score_statistics(session, 999_999)

    assert result.state == EMPTY_STATE
    assert result.eligible_finalized_score_count == 0
    assert result.as_payload() == {
        "state": "empty",
        "eligible_finalized_score_count": 0,
    }


# ---------------------------------------------------------------------------
# Count integrity
# ---------------------------------------------------------------------------


def test_count_matches_the_number_of_contributing_scores(session):
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.SUBMITTED, None),
            (AttemptStatus.TIMED_OUT, "12.00"),
            (AttemptStatus.IN_PROGRESS, None),
            (AttemptStatus.INTERRUPTED, "14.00"),
            (AttemptStatus.CANCELLED, "99.00"),
        ],
    )

    result = load_exam_score_statistics(session, 1)

    assert result.eligible_finalized_score_count == 3
    assert result.average_score == _dec("12.00")


def test_count_is_an_integer_and_never_a_boolean(session):
    _seed(session, [(AttemptStatus.SUBMITTED, "10.00")])

    result = load_exam_score_statistics(session, 1)

    assert isinstance(result.eligible_finalized_score_count, int)
    assert not isinstance(result.eligible_finalized_score_count, bool)


# ---------------------------------------------------------------------------
# Payload shape (Issue #43 parity)
# ---------------------------------------------------------------------------


def test_available_payload_matches_the_issue_43_shape(session):
    _seed(
        session,
        [
            (AttemptStatus.SUBMITTED, "10.00"),
            (AttemptStatus.SUBMITTED, "15.00"),
        ],
    )

    payload = load_exam_score_statistics(session, 1).as_payload()

    assert set(payload) == {"state", "data"}
    assert payload["state"] == "available"
    assert set(payload["data"]) == {
        "eligible_finalized_score_count",
        "average_score",
        "minimum_score",
        "maximum_score",
    }
    assert payload["data"]["eligible_finalized_score_count"] == 2
    assert payload["data"]["average_score"] == _dec("12.50")
    assert payload["data"]["minimum_score"] == _dec("10.00")
    assert payload["data"]["maximum_score"] == _dec("15.00")


def test_empty_payload_matches_the_issue_43_shape(session):
    payload = load_exam_score_statistics(session, 1).as_payload()

    assert payload == {"state": "empty", "eligible_finalized_score_count": 0}
    assert "data" not in payload


def test_payload_carries_no_candidate_or_attempt_information(session):
    _add(
        session,
        AttemptStatus.SUBMITTED,
        attempt_id=42,
        exam_id=7,
        score="11.00",
        candidate_id=1234,
    )
    session.commit()

    payload = load_exam_score_statistics(session, 7).as_payload()

    rendered = repr(payload)
    for forbidden in ("candidate", "1234", "42", "attempt_id", "max_score"):
        assert forbidden not in rendered


# ---------------------------------------------------------------------------
# Query behaviour and data minimization
# ---------------------------------------------------------------------------


def test_query_selects_only_the_four_aggregates():
    query = build_exam_score_statistics_query(1)

    selected = [str(column) for column in query.selected_columns]

    assert len(selected) == 4
    assert selected[0] == "count(assessment_attempts.official_score)"
    assert selected[1] == "avg(assessment_attempts.official_score)"
    assert selected[2] == "min(assessment_attempts.official_score)"
    assert selected[3] == "max(assessment_attempts.official_score)"


def test_query_filters_by_exam_status_and_non_null_score():
    query = build_exam_score_statistics_query(5)

    rendered = str(query)

    assert "assessment_attempts.exam_id = " in rendered
    assert "assessment_attempts.status IN " in rendered
    assert "assessment_attempts.official_score IS NOT NULL" in rendered


def test_query_binds_the_requested_exam_id():
    query = build_exam_score_statistics_query(5)

    assert 5 in query.compile().params.values()


def test_query_never_selects_max_score():
    query = build_exam_score_statistics_query(1)

    assert "max_score" not in str(query)


def test_loader_never_loads_attempt_entities(session):
    _seed(session, [(AttemptStatus.SUBMITTED, "10.00")])

    row = session.execute(build_exam_score_statistics_query(1)).one()

    assert not hasattr(row, "__table__")


# ---------------------------------------------------------------------------
# Result invariants
# ---------------------------------------------------------------------------


def test_available_result_requires_a_positive_count():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=AVAILABLE_STATE,
            eligible_finalized_score_count=0,
            average_score=_dec("1"),
            minimum_score=_dec("1"),
            maximum_score=_dec("1"),
        )


def test_available_result_requires_all_three_statistics():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=AVAILABLE_STATE,
            eligible_finalized_score_count=1,
            average_score=_dec("1"),
            minimum_score=_dec("1"),
        )


def test_available_result_rejects_a_float_score():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=AVAILABLE_STATE,
            eligible_finalized_score_count=1,
            average_score=1.5,
            minimum_score=_dec("1"),
            maximum_score=_dec("2"),
        )


def test_available_result_rejects_out_of_order_statistics():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=AVAILABLE_STATE,
            eligible_finalized_score_count=3,
            average_score=_dec("30"),
            minimum_score=_dec("10"),
            maximum_score=_dec("20"),
        )


def test_available_result_rejects_a_minimum_above_the_average():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=AVAILABLE_STATE,
            eligible_finalized_score_count=2,
            average_score=_dec("10"),
            minimum_score=_dec("20"),
            maximum_score=_dec("30"),
        )


def test_empty_result_requires_a_zero_count():
    with pytest.raises(ValueError):
        ExamScoreStatistics(state=EMPTY_STATE, eligible_finalized_score_count=1)


def test_empty_result_rejects_carried_statistics():
    with pytest.raises(ValueError):
        ExamScoreStatistics(
            state=EMPTY_STATE,
            eligible_finalized_score_count=0,
            average_score=_dec("1"),
        )


@pytest.mark.parametrize("count", [-1, 1.0, "1", None, True])
def test_count_rejects_a_non_integer_or_negative_value(count):
    with pytest.raises(ValueError):
        ExamScoreStatistics(state=EMPTY_STATE, eligible_finalized_score_count=count)


def test_result_rejects_an_unknown_state():
    with pytest.raises(ValueError):
        ExamScoreStatistics(state="unavailable", eligible_finalized_score_count=0)


def test_result_is_frozen(session):
    result = load_exam_score_statistics(session, 1)

    with pytest.raises(Exception):
        result.state = AVAILABLE_STATE


# ---------------------------------------------------------------------------
# Import hygiene: no Agent, LLM, HTTP, or classifier dependency
# ---------------------------------------------------------------------------


def test_service_does_not_import_agent_llm_or_http_modules():
    import ast
    from pathlib import Path

    source = Path(report.__file__).read_text(encoding="utf-8")
    roots = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])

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
        "ExamScoreStatistics",
        "load_exam_score_statistics",
        "build_exam_score_statistics_query",
        "ELIGIBLE_STATUSES",
        "AVAILABLE_STATE",
        "EMPTY_STATE",
    ):
        assert name in report.__all__


def test_loader_does_not_open_a_network_connection(session, monkeypatch):
    import socket

    def _explode(*args, **kwargs):
        raise AssertionError("the report must not open a network connection")

    monkeypatch.setattr(socket, "socket", _explode)
    monkeypatch.setattr(socket, "create_connection", _explode)

    _seed(session, [(AttemptStatus.SUBMITTED, "10.00")])

    assert load_exam_score_statistics(session, 1).eligible_finalized_score_count == 1
