"""The four approved AI-FR-04 reporting categories.

This is the single authoritative definition of the report-category value set on
the Backend side. It is a plain domain enum with no dependency on SQLAlchemy,
Pydantic, FastAPI, or any database model, so the query classifier, the report
calculators, and the API schemas can import the same definition without
creating a layering dependency.

Why the values are duplicated
-----------------------------
The Agent Service owns its own ``ReportingCategory`` enum in
``agents/agent_service/app/schemas/hr_reporting.py`` (Issue #43). The Backend
cannot import it: the two services are separate deployments, and the Backend
deliberately stopped importing the old shared ``okala_ai`` package, whose
reporting contract overlapped with the Agent Service's.

The duplication is therefore intentional, and the two definitions are kept in
step by a parity test that compares the string values rather than by a shared
runtime dependency. The values must remain exactly these four strings, because
they are the wire identifiers the Agent Service contract accepts.
"""

from enum import Enum


class ReportingCategory(str, Enum):
    """The four approved AI-FR-04 report categories."""

    ATTEMPT_COUNTS_BY_STATUS = "attempt_counts_by_status"
    EXAM_SCORE_STATISTICS = "exam_score_statistics"
    ATTEMPTS_WITH_HIGHEST_EVENT_COUNT = "attempts_with_highest_event_count"
    RECORDING_COMPLETENESS = "recording_completeness"
