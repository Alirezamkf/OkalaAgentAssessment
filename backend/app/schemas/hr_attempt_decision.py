"""Strict request/response contracts for the HR attempt decision endpoint (Issue #162).

The request carries one field and nothing else. Administrator identity and the
decision timestamp are deliberately absent from the contract: both are resolved
by the backend, the first from the authenticated session and the second from the
server clock. A client that sends either one is refused by ``StrictModel``
rather than quietly ignored, so an attempt to set them is visible in the
response instead of being silently dropped.
"""

from datetime import datetime, timezone
from typing import Literal

from pydantic import field_validator

from app.models.assessment_attempt import HRDecision
from app.schemas.base import StrictModel

#: The three decisions an administrator may record, spelled as the API spells
#: them. ``Unset`` is the column's initial state rather than a decision, so it is
#: not a member of this type at all: a request carrying it fails validation
#: before any handler runs, which is a stronger guarantee than a runtime check.
#: The service enforces the same set independently in
#: ``RECORDABLE_HR_DECISIONS``, so neither layer relies on the other.
RecordableDecision = Literal["Accepted", "Rejected", "Needs Review"]


class HRAttemptDecisionRequest(StrictModel):
    """The only field a client may send when recording a decision.

    ``extra="forbid"`` from ``StrictModel`` is what makes the omission of
    ``hr_decided_by_id`` and ``hr_decision_updated_at`` enforceable: they are not
    merely unsupported, they are rejected.
    """

    decision: RecordableDecision


class HRAttemptDecisionResponse(StrictModel):
    """The persisted decision state of one attempt, and nothing else.

    ``hr_decided_by_id`` is declared non-optional even though the column is
    nullable. A successful decision always sets it -- the
    ``ck_assessment_attempts_hr_decision_consistency`` constraint requires all
    three columns together -- so a null here would mean the invariant was broken,
    and reporting that as a response field would hide it.
    """

    attempt_id: int
    hr_decision: HRDecision
    hr_decided_by_id: int
    hr_decision_updated_at: datetime

    @field_validator("hr_decision_updated_at")
    @classmethod
    def normalize_to_utc(cls, value: datetime) -> datetime:
        """Return the instant as an explicit UTC datetime.

        The service always writes UTC, but SQLite drops ``tzinfo`` on the way
        back out while PostgreSQL preserves it. Without this, the same decision
        would serialize with an offset on one backend and without one on the
        other, and a client would have to guess which. Attaching UTC to a naive
        value is not a guess here: UTC is the only thing this column ever holds.
        """

        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
