"""Backend-owned highest-event-count report for AI-FR-04 category 3 (Issue #47).

Scope
-----
This module is the single place where the third AI-FR-04 report is calculated. It
counts persisted ``attempt_events`` rows per attempt for one exam, finds the
positive maximum, and returns every attempt tied at it. It does not classify the
HR query (Issue #44), does not call the Agent Service, does not authorize, and
persists nothing.

PRD AI-FR-04 (page 10) asks for «تلاش‌های دارای بیشترین تعداد رخداد» — the
attempts with the highest number of events. Unlike category 2, which is explicitly
«یک آزمون», category 3 carries no scope qualifier in the PRD. The scope is
therefore supplied by the caller as a required ``exam_id``: every other report in
this codebase is exam-scoped, and a default or optional scope would let a caller
silently run the report across every exam. The service never widens the scope it
is given.

Event types (PRD section 8, page 11; Issue #18 refinement)
----------------------------------------------------------
The approved PRD event table (section 8, page 11) lists **eleven** event types.
``TabVisible`` does not appear anywhere in the PRD; it is an explicit
product-owner refinement recorded in Issue #18 and implemented in the ORM, the
``20261201_0000_add_tab_visible_event`` migration, and the database ERD. The
application therefore recognises **twelve** approved event types, and this report
counts all twelve — but only eleven of them originate in the PRD, and this module
does not claim otherwise.

``TabHidden``, ``TabVisible``, and ``Reentered`` stay three distinct values. No
event is rewritten into another, and ``TabVisible`` is never folded into
``Reentered``.

Invalid persisted event types
-----------------------------
An event type outside the twelve approved values is rejected with a typed error,
never skipped. Dropping such a row would silently understate an attempt's count
and could change which attempt holds the maximum, which AI-FR-04's deterministic
calculation requirement forbids. The error message never carries the offending
stored value, so a malformed row cannot leak assessment data into a log or an
error response.

Empty results
-------------
Two distinct situations both yield ``empty``:

* no attempts exist in the requested exam; and
* attempts exist but none has a recorded event.

Both are "no recorded events to report", which is the outcome the Issue #43
contract expresses as ``empty``. Listing every attempt as tied at a maximum of
zero would tell HR nothing and read as an accusation of nothing, so it is not
done. Retention purges ``attempt_events`` (``retention_purge``), so a post-purge
exam also reports ``empty``; that is the honest outcome, and no extra field
distinguishes it from a genuinely event-free exam.

Authorization boundary
----------------------
The caller MUST authorize access before invoking this loader. It enforces no
permission of its own. PRD section 4 (page 3) defines exactly three roles and
scopes HR Admin to the exam data its role permits; it defines no per-exam
ownership rule, and no such rule exists in the codebase, so none is invented
here. The API or workflow layer that exposes this report owns authentication and
authorization, exactly as the Issue #35 provider and the Issue #45 and #46
reports leave authorization to their callers.

Data boundary (AI-FR-05)
------------------------
The query projects only ``attempt_id``, ``event_type``, and a row count, and the
Agent-facing payload carries only two integers. Nothing else leaves the database:
no candidate identity or contact data, no answers or answer keys, no question
text, no recording metadata or paths, no ``event_metadata``, no timestamps.
AI-FR-05 (page 11) permits only the counted result of the four categories to
reach the model, and this result is that counted result for category 3.

Attempt identifiers stay in the Backend so HR can receive the permitted attempt
details separately from the model's sentence. ``tied_attempt_ids`` is part of the
result but is deliberately excluded from ``as_payload()``.

Review signal, not a verdict
----------------------------
PRD section 8 (page 11) states «رخداد، نشانه بازبینی است نه اثبات تقلب» — an
event is a review signal, not proof of cheating — and that a tab change may be
harmless. A high event count is therefore never evidence of dishonesty or poor
candidate quality, and this report feeds no score, no HR decision, and no
suitability judgement.

Result shape
------------
``HighestEventCountReport`` is shape-compatible with the Issue #43
``HighestEventCountInput`` envelope without importing it. ``state`` is the
envelope discriminator and ``as_payload()`` returns the envelope body:

* available: ``{"state": "available", "data": {...}}``
* empty: ``{"state": "empty"}``
"""

from dataclasses import dataclass
from enum import Enum

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt
from app.models.attempt_event import AttemptEvent, AttemptEventType

__all__ = [
    "AVAILABLE_STATE",
    "EMPTY_STATE",
    "HighestEventCountReport",
    "UnknownReportedEventTypeError",
    "build_highest_event_count_query",
    "load_highest_event_count_report",
]

AVAILABLE_STATE = "available"
EMPTY_STATE = "empty"


class UnknownReportedEventTypeError(RuntimeError):
    """A persisted event type is not one of the twelve approved values.

    Rejected rather than skipped. The event type column is a native PostgreSQL
    enum restricted to the twelve values, so this cannot occur in a well-formed
    database; if it ever does, dropping the row would understate the count and
    could change which attempt holds the maximum. The message never carries the
    offending stored value, so a malformed row cannot leak assessment data into a
    log or an error response.
    """

    code = "highest_event_count_unknown_event_type"
    message = "A persisted attempt event has an unapproved event type."

    def __init__(self, message: str | None = None) -> None:
        super().__init__(message or self.message)


def _is_count(value: object) -> bool:
    """True for a real ``int``, excluding ``bool``.

    ``bool`` is an ``int`` subclass, so ``True`` would otherwise pass as a count
    of one. A count is a row tally, never a flag.
    """

    return isinstance(value, int) and not isinstance(value, bool)


@dataclass(frozen=True)
class HighestEventCountReport:
    """The AI-FR-04 highest-event-count report for one exam.

    Two shapes share one type because Issue #43 discriminates them by ``state``:
    an ``available`` result carries a positive maximum and the attempts tied at
    it, an ``empty`` result carries neither. The invariants are enforced on
    construction, so a caller can never read a half-built report, a report whose
    tied count disagrees with its identifiers, or an empty result that quietly
    carries numbers.

    ``tied_attempt_ids`` is Backend-only: it is part of the result so HR can
    receive the permitted attempt details, and ``as_payload()`` deliberately
    omits it so no attempt identifier reaches the Agent Service.
    """

    state: str
    maximum_recorded_event_count: int | None = None
    tied_attempt_count: int | None = None
    tied_attempt_ids: tuple[int, ...] = ()

    def __post_init__(self) -> None:
        if self.state not in (AVAILABLE_STATE, EMPTY_STATE):
            raise ValueError("state must be 'available' or 'empty'")

        # A tuple is required, not merely a sequence. A mutable list would let a
        # caller rewrite the report after construction and break the invariants
        # below, so it is rejected rather than silently converted: converting
        # would hide a caller that meant to keep a mutable handle on the result.
        if not isinstance(self.tied_attempt_ids, tuple):
            raise ValueError("tied_attempt_ids must be a tuple of attempt ids")
        for attempt_id in self.tied_attempt_ids:
            if not _is_count(attempt_id):
                raise ValueError("tied_attempt_ids must contain only integers")
            if attempt_id <= 0:
                raise ValueError("tied_attempt_ids must contain positive attempt ids")

        if self.state == EMPTY_STATE:
            if self.maximum_recorded_event_count is not None:
                raise ValueError("an empty result carries no maximum event count")
            if self.tied_attempt_count is not None:
                raise ValueError("an empty result carries no tied attempt count")
            if self.tied_attempt_ids:
                raise ValueError("an empty result carries no tied attempt ids")
            return

        if not _is_count(self.maximum_recorded_event_count):
            raise ValueError("maximum_recorded_event_count must be an integer")
        if self.maximum_recorded_event_count < 1:
            raise ValueError(
                "an available result requires a positive maximum event count"
            )
        if not _is_count(self.tied_attempt_count):
            raise ValueError("tied_attempt_count must be an integer")
        if self.tied_attempt_count < 1:
            raise ValueError("an available result requires at least one tied attempt")
        if self.tied_attempt_count != len(self.tied_attempt_ids):
            raise ValueError("tied_attempt_count must match the number of attempt ids")
        if len(set(self.tied_attempt_ids)) != len(self.tied_attempt_ids):
            raise ValueError("tied_attempt_ids must be unique")
        if tuple(sorted(self.tied_attempt_ids)) != self.tied_attempt_ids:
            raise ValueError("tied_attempt_ids must be in ascending order")

    def as_payload(self) -> dict[str, object]:
        """Return the Issue #43 envelope body for this result.

        The available form nests its two aggregates under ``data``; the empty form
        carries only the discriminator, matching the Issue #43 variants. Attempt
        identifiers are never included: they stay in the Backend.
        """

        if self.state == EMPTY_STATE:
            return {"state": EMPTY_STATE}

        return {
            "state": AVAILABLE_STATE,
            "data": {
                "maximum_recorded_event_count": self.maximum_recorded_event_count,
                "tied_attempt_count": self.tied_attempt_count,
            },
        }


def _coerce_event_type(value: object) -> AttemptEventType:
    """Map a stored event type onto the approved twelve-value enum.

    Accepts the ORM enum member or its raw string, and rejects anything else.
    ``TabHidden``, ``TabVisible``, and ``Reentered`` stay three distinct values;
    no event is rewritten into another.
    """

    raw = value.value if isinstance(value, Enum) else value
    try:
        return AttemptEventType(raw)
    except ValueError:
        raise UnknownReportedEventTypeError() from None


def build_highest_event_count_query(exam_id: int | None = None) -> Select:
    """Build the read-only per-attempt event tally for one exam.

    Only ``attempt_id``, ``event_type``, and a row count are selected, so no
    attempt entity is loaded and no other column can reach the result through a
    mapping mistake. ``event_type`` is selected deliberately: it is what makes
    SQLAlchemy validate every stored value against the approved enum, so an
    unapproved type fails loudly instead of being counted.

    The join to ``assessment_attempts`` is what scopes the report to one exam;
    there is no other filter, and an attempt with no events produces no row.
    """

    query = (
        select(
            AttemptEvent.attempt_id,
            AttemptEvent.event_type,
            func.count(),
        )
        .join(AssessmentAttempt, AssessmentAttempt.id == AttemptEvent.attempt_id)
    )
    if exam_id is not None:
        if isinstance(exam_id, bool) or not isinstance(exam_id, int) or exam_id <= 0:
            raise ValueError("exam_id must be a positive integer when supplied")
        query = query.where(AssessmentAttempt.exam_id == exam_id)
    return query.group_by(AttemptEvent.attempt_id, AttemptEvent.event_type)


def load_highest_event_count_report(
    db: Session,
    *,
    exam_id: int | None = None,
) -> HighestEventCountReport:
    """Return the highest-event-count report for the supplied reporting scope.

    The PRD does not attach an exam qualifier to this category. When ``exam_id``
    is omitted, count events across the authorized reporting scope; when supplied
    by the caller, restrict the calculation to that exam. In either case, return
    every attempt tied at the positive maximum. An empty scope or a scope with no
    recorded events returns ``empty`` rather than fabricating a zero-event tie.
    """

    try:
        rows = db.execute(build_highest_event_count_query(exam_id)).all()
    except LookupError as exc:
        # The ORM enum is declared with validate_strings=True, so SQLAlchemy
        # rejects an unapproved stored value while it processes the result rows,
        # before the mapping below runs. It raises the built-in ``LookupError``
        # itself, so match that exact type: ``KeyError`` and ``IndexError`` are
        # also ``LookupError`` subclasses, and a genuine database failure must
        # never be reported as an unknown event type. Anything that is not the
        # exact enum lookup error propagates unchanged.
        if type(exc) is not LookupError:
            raise
        raise UnknownReportedEventTypeError() from None

    # Tally per attempt. Every row comes from a GROUP BY over existing events, so
    # each row's count is at least one and an attempt absent from this mapping
    # simply has no recorded events.
    totals: dict[int, int] = {}
    for attempt_id, event_type, count in rows:
        # Coerced even though the enum already validated the value: this keeps the
        # twelve-value contract explicit at the one place that consumes it, and
        # rejects an unapproved type that somehow bypassed result processing.
        _coerce_event_type(event_type)
        totals[attempt_id] = totals.get(attempt_id, 0) + count

    if not totals:
        return HighestEventCountReport(state=EMPTY_STATE)

    maximum = max(totals.values())
    tied_attempt_ids = tuple(
        sorted(attempt_id for attempt_id, total in totals.items() if total == maximum)
    )

    return HighestEventCountReport(
        state=AVAILABLE_STATE,
        maximum_recorded_event_count=maximum,
        tied_attempt_count=len(tied_attempt_ids),
        tied_attempt_ids=tied_attempt_ids,
    )
