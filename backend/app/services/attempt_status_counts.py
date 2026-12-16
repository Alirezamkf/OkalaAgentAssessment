"""Backend-owned attempt counts by status for AI-FR-04 category 1 (Issue #45).

Scope
-----
This module is the single place where the counts behind the first AI-FR-04
report are calculated. It reads persisted ``assessment_attempts`` rows,
aggregates them by status, and returns a frozen result. It does not classify the
HR query (Issue #44), does not call the Agent Service, does not authorize, and
persists nothing.

The legacy caller may request a global aggregate. AI-FR-04 reporting passes the
selected ``exam_id`` and receives only the six grouped status counts for that
exam; no attempt entity or candidate detail is materialized.

Authorization boundary
----------------------
The caller MUST authorize access before invoking this loader. It enforces no
permission of its own: it trusts that the caller may read aggregate assessment
data and returns the same six counts to every caller. The API layer that exposes
this report (later reporting integration work) owns authentication and
authorization, exactly as the Issue #35 provider leaves authorization to its
caller.

Data boundary (AI-FR-05)
------------------------
Exactly two facts leave the database: the attempt status and how many attempts
hold it. The query groups by the status column and aggregates a row count, so no
attempt entity is materialized and no related table is touched: no candidate
identity or contact data, no scores, no HR decision, no question or answer
content, no answer key, no recording metadata or paths, no event payloads.
AI-FR-05 (page 11) permits only the counted result of the four categories to
reach the model, and this result is that counted result for category 1.

Result shape
------------
``AttemptStatusCounts`` is shape-compatible with the Issue #43
``AttemptCountsByStatusInput`` envelope without importing it. ``state`` is the
envelope discriminator (``"available"``) and ``as_payload()`` returns the
``data`` object, ``{"status_counts": [{"status": ..., "count": ...}]}``. The
Backend must not import across the service boundary, so the shape is mirrored
deliberately and pinned by tests.

Every result is ``available``. An attempts table with no rows is a real answer
of zero, not an absence of a result, so the six statuses are always present and a
status with no attempts reports ``0``. ``empty`` is never returned for this
category: Issue #43 defines it for categories that can have no eligible input,
whereas a count is well defined at zero.
"""

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus

__all__ = [
    "AVAILABLE_STATE",
    "AttemptStatusCount",
    "AttemptStatusCounts",
    "UnknownAttemptStatusError",
    "build_attempt_status_count_query",
    "load_attempt_status_counts",
]

AVAILABLE_STATE = "available"


class UnknownAttemptStatusError(RuntimeError):
    """A persisted attempt status is not one of the six approved values.

    Rejected rather than skipped. The status column carries a CHECK constraint
    enumerating the six values (``native_enum=False``), so this cannot occur in a
    well-formed database; if it ever does, dropping the row would silently
    understate the report, which AI-FR-04 forbids. The message never carries the
    offending stored value, so a malformed row cannot leak assessment data into a
    log or an error response.
    """

    code = "attempt_status_unknown"
    message = "A persisted assessment attempt has an unapproved status."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)


@dataclass(frozen=True)
class AttemptStatusCount:
    """One approved attempt status and how many attempts hold it."""

    status: AttemptStatus
    count: int

    def __post_init__(self) -> None:
        if not isinstance(self.status, AttemptStatus):
            raise ValueError("status must be an AttemptStatus")
        # ``bool`` is an ``int`` subclass, so a ``True`` would otherwise pass as
        # a count of one. A count is a row tally, never a flag.
        if isinstance(self.count, bool) or not isinstance(self.count, int):
            raise ValueError("count must be an integer")
        if self.count < 0:
            raise ValueError("count must be zero or greater")


@dataclass(frozen=True)
class AttemptStatusCounts:
    """The AI-FR-04 status report: one count for each of the six statuses.

    ``status_counts`` always holds exactly six entries in PRD order, which is the
    ``AttemptStatus`` declaration order. The invariant is enforced on
    construction, so a caller can never read a partial report, a report with a
    duplicated status, or one whose order silently drifted from the enum.
    """

    state: str
    status_counts: tuple[AttemptStatusCount, ...]

    def __post_init__(self) -> None:
        if self.state != AVAILABLE_STATE:
            raise ValueError("the status report is always an available result")
        # A tuple is required, not merely a sequence. A mutable list would let a
        # caller rewrite the report after construction and break the invariants
        # below, so it is rejected rather than silently converted: converting
        # would hide a caller that meant to keep a mutable handle on the result.
        if not isinstance(self.status_counts, tuple):
            raise ValueError("status_counts must be a tuple of AttemptStatusCount")
        if len(self.status_counts) != len(AttemptStatus):
            raise ValueError("status_counts must contain each approved status once")
        for item in self.status_counts:
            if not isinstance(item, AttemptStatusCount):
                raise ValueError("status_counts must contain only AttemptStatusCount")
        if tuple(item.status for item in self.status_counts) != tuple(AttemptStatus):
            raise ValueError("status_counts must list every approved status in order")

    def as_payload(self) -> dict[str, list[dict[str, str | int]]]:
        """Return the Issue #43 ``data`` object for this result.

        ``state`` is the envelope discriminator and is not repeated here; a
        caller assembling the envelope reads ``state`` and this payload
        separately.
        """

        return {
            "status_counts": [
                {"status": item.status.value, "count": item.count}
                for item in self.status_counts
            ]
        }


def _coerce_status(value: object) -> AttemptStatus:
    """Map a stored status onto the approved six-value enum.

    Accepts the ORM enum member or its raw string, and rejects anything else.
    """

    raw = value.value if isinstance(value, Enum) else value
    try:
        return AttemptStatus(raw)
    except ValueError:
        raise UnknownAttemptStatusError() from None


def build_attempt_status_count_query(*, exam_id: int | None = None) -> Select:
    """Build the read-only aggregate over the attempt status column.

    Only the status column is selected, alongside the row count, so no attempt
    entity is loaded and no other column can reach the result through a mapping
    mistake. When supplied, ``exam_id`` restricts the aggregate to that exam.
    """

    query = select(AssessmentAttempt.status, func.count())
    if exam_id is not None:
        query = query.where(AssessmentAttempt.exam_id == exam_id)
    return query.group_by(AssessmentAttempt.status)


def load_attempt_status_counts(
    db: Session, *, exam_id: int | None = None
) -> AttemptStatusCounts:
    """Return the AI-FR-04 attempt counts for all six statuses.

    A status with no attempts is reported as ``0`` rather than omitted, so the
    result always holds six entries. Supplying ``exam_id`` scopes the report to
    the selected exam; omitting it preserves the existing global report caller.
    """

    try:
        rows = db.execute(build_attempt_status_count_query(exam_id=exam_id)).all()
    except LookupError as exc:
        # The ORM enum is declared with validate_strings=True, so SQLAlchemy
        # rejects an unapproved stored value while it processes the result rows,
        # before the mapping below runs. It raises the built-in ``LookupError``
        # itself, so match that exact type: ``KeyError`` and ``IndexError`` are
        # also ``LookupError`` subclasses, and a genuine database failure must
        # never be reported as an unknown status. Anything that is not the exact
        # enum lookup error propagates unchanged.
        if type(exc) is not LookupError:
            raise
        raise UnknownAttemptStatusError() from None

    counts = {status: 0 for status in AttemptStatus}
    for status_value, total in rows:
        counts[_coerce_status(status_value)] = total
    return AttemptStatusCounts(
        state=AVAILABLE_STATE,
        status_counts=tuple(
            AttemptStatusCount(status=status, count=counts[status])
            for status in AttemptStatus
        ),
    )
