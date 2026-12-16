"""Backend-owned exam score statistics for AI-FR-04 category 2 (Issue #46).

Scope
-----
This module is the single place where the statistics behind the second AI-FR-04
report are calculated. It reads persisted ``assessment_attempts`` rows for one
exam, aggregates the stored final scores, and returns a frozen result. It does
not classify the HR query (Issue #44), does not call the Agent Service, does not
authorize, and persists nothing.

The report is scoped to one exam. PRD AI-FR-04 (page 10) asks for «میانگین،
کمینه و بیشینه نمره یک آزمون» — the average, minimum, and maximum score of *one
exam* — so ``exam_id`` is part of the report's definition, not an added
dimension.

Eligibility (AI-FR-04, FR-25, FR-28)
-------------------------------------
An attempt contributes a score only when both conditions hold:

* its status is ``Submitted``, ``Timed Out``, or ``Interrupted``; and
* its stored ``official_score`` is not NULL.

AI-FR-04 excludes cancelled and not-started attempts. FR-28 (page 9) states the
total score is empty for ``Not Started``, ``In Progress``, and ``Cancelled``, so
those three are exactly the excluded set and the other three terminal statuses
are the eligible set. FR-25 (page 9) fixes the score itself: after a terminal
status other than ``Cancelled`` it is the sum of the weights of correctly
answered questions.

A NULL stored score is excluded, never treated as zero. FR-25's rule that an
unanswered question scores zero is a *scoring* rule about questions inside one
attempt; it says nothing about an attempt whose final score was never stored.
Coercing NULL to ``0`` here would fabricate a measurement and drag the average
down, which AI-FR-04's deterministic-calculation requirement forbids.

This module reads ``official_score`` and never derives it. Recomputing FR-25 from
answers and question weights would put the scoring rule in a second place and
make the report disagree with the stored score it is meant to describe.

Score validity
--------------
``official_score`` is ``Numeric(10, 2)`` and nullable, with no CHECK constraint
tying it to ``max_score`` or to a non-negative range. This service therefore does
not assume the database guarantees a sane score: it neither validates, clamps,
nor corrects a stored value. Reporting a stored score as stored is the honest
behaviour for a statistics reader; score validation belongs to whichever work
implements FR-25. ``max_score`` is not part of the requested statistics and is
never read.

Authorization boundary
----------------------
The caller MUST authorize access before invoking this loader. It enforces no
permission of its own. PRD section 4 (page 3) defines exactly three roles and
scopes HR Admin to the exam data its role permits; it defines no per-exam
ownership rule, and no such rule exists in the codebase, so none is invented
here. The API or workflow layer that exposes this report owns authentication and
authorization, exactly as the Issue #35 provider and the Issue #45 report leave
authorization to their callers.

Exam existence
--------------
A nonexistent ``exam_id`` yields the same empty result as an exam with no
eligible scores: both are "no eligible finalized scores", which is the outcome
the contract defines. Distinguishing them needs an existence check at the API
boundary, where a 404 is meaningful; this service does not query for the exam.

Data boundary (AI-FR-05)
------------------------
Exactly four numbers leave the database: how many scores were eligible, and their
average, minimum, and maximum. The query aggregates in SQL and projects only
those aggregates, so no attempt entity is materialized and no related table is
touched: no candidate identity or contact data, no per-attempt rows or attempt
IDs, no answers or answer keys, no question text, no recording metadata or paths,
no event payloads. AI-FR-05 (page 11) permits only the counted result of the four
categories to reach the model, and this result is that counted result for
category 2.

Result shape
------------
``ExamScoreStatistics`` is shape-compatible with the Issue #43
``ExamScoreStatisticsInput`` envelope without importing it. ``state`` is the
envelope discriminator and ``as_payload()`` returns the envelope body:

* available: ``{"state": "available", "data": {...}}``
* empty: ``{"state": "empty", "eligible_finalized_score_count": 0}``

The Backend must not import across the service boundary, so the shape is mirrored
deliberately and pinned by tests. Scores stay ``Decimal`` end to end: they are
never converted to ``float``, and the average is never rounded or quantized,
because the PRD specifies no rounding convention and inventing one would make the
reported figure disagree with the stored data.
"""

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session

from app.models.assessment_attempt import AssessmentAttempt, AttemptStatus
from app.models.exam import Exam

__all__ = [
    "AVAILABLE_STATE",
    "ELIGIBLE_STATUSES",
    "EMPTY_STATE",
    "ExamScoreStatistics",
    "build_exam_score_statistics_query",
    "load_exam_score_statistics",
]

AVAILABLE_STATE = "available"
EMPTY_STATE = "empty"

#: The three terminal statuses that can carry a final score.
#:
#: AI-FR-04 excludes cancelled and not-started attempts; FR-28 (page 9) states the
#: total score is empty for ``Not Started``, ``In Progress``, and ``Cancelled``.
#: These three are exactly the remainder, so the eligibility rule has one owner
#: and cannot drift from the PRD.
ELIGIBLE_STATUSES: tuple[AttemptStatus, ...] = (
    AttemptStatus.SUBMITTED,
    AttemptStatus.TIMED_OUT,
    AttemptStatus.INTERRUPTED,
)


def _is_decimal(value: object) -> bool:
    """True for a real ``Decimal``, excluding ``bool`` and ``int``.

    A score is a database ``NUMERIC`` value. ``int`` is accepted only through
    ``Decimal`` conversion by the caller, never silently here, so a stray flag or
    row count cannot masquerade as a score.
    """

    return isinstance(value, Decimal) and not isinstance(value, bool)


@dataclass(frozen=True)
class ExamScoreStatistics:
    """The AI-FR-04 score report for one exam.

    Two shapes share one type because Issue #43 discriminates them by ``state``:
    an ``available`` result carries a positive count and all three statistics, an
    ``empty`` result carries a zero count and no statistics at all. The invariants
    are enforced on construction, so a caller can never read a half-built
    statistic set or an empty result that quietly carries numbers.
    """

    state: str
    eligible_finalized_score_count: int
    average_score: Decimal | None = None
    minimum_score: Decimal | None = None
    maximum_score: Decimal | None = None

    def __post_init__(self) -> None:
        if self.state not in (AVAILABLE_STATE, EMPTY_STATE):
            raise ValueError("state must be 'available' or 'empty'")

        # ``bool`` is an ``int`` subclass, so ``True`` would otherwise pass as a
        # count of one. A count is a row tally, never a flag.
        if isinstance(self.eligible_finalized_score_count, bool) or not isinstance(
            self.eligible_finalized_score_count, int
        ):
            raise ValueError("eligible_finalized_score_count must be an integer")
        if self.eligible_finalized_score_count < 0:
            raise ValueError("eligible_finalized_score_count must be zero or greater")

        scores = (self.average_score, self.minimum_score, self.maximum_score)

        if self.state == EMPTY_STATE:
            if self.eligible_finalized_score_count != 0:
                raise ValueError("an empty result requires a zero score count")
            if any(score is not None for score in scores):
                raise ValueError("an empty result carries no score statistics")
            return

        if self.eligible_finalized_score_count <= 0:
            raise ValueError("an available result requires at least one finalized score")
        for score in scores:
            if not _is_decimal(score):
                raise ValueError("an available result requires all three statistics")
            if not score.is_finite():
                raise ValueError("score statistics must be finite")
        # Issue #43 enforces the same ordering; pinning it here means a bad
        # aggregate fails at construction rather than at the wire boundary.
        if not self.minimum_score <= self.average_score <= self.maximum_score:
            raise ValueError(
                "minimum_score must be <= average_score <= maximum_score"
            )

    def as_payload(self) -> dict[str, object]:
        """Return the Issue #43 envelope body for this result.

        The available form nests its statistics under ``data``; the empty form
        carries the zero count directly, matching the two Issue #43 variants.
        """

        if self.state == EMPTY_STATE:
            return {
                "state": EMPTY_STATE,
                "eligible_finalized_score_count": 0,
            }

        return {
            "state": AVAILABLE_STATE,
            "data": {
                "eligible_finalized_score_count": self.eligible_finalized_score_count,
                "average_score": self.average_score,
                "minimum_score": self.minimum_score,
                "maximum_score": self.maximum_score,
            },
        }


def build_exam_score_statistics_query(exam_id: int) -> Select:
    """Build the read-only aggregate over one exam's eligible final scores.

    Only four aggregates are selected, so no attempt entity is loaded and no
    other column can reach the result through a mapping mistake. ``COUNT`` is
    applied to ``official_score`` rather than to ``*`` so the count and the
    statistics always describe the same rows.
    """

    return select(
        func.count(AssessmentAttempt.official_score),
        func.avg(AssessmentAttempt.official_score),
        func.min(AssessmentAttempt.official_score),
        func.max(AssessmentAttempt.official_score),
    ).where(
        AssessmentAttempt.exam_id == exam_id,
        AssessmentAttempt.status.in_(ELIGIBLE_STATUSES),
        AssessmentAttempt.official_score.is_not(None),
    )


def build_exam_template_score_statistics_query(exam_template_id: int) -> Select:
    """Build the read-only aggregate over all exams created from one template."""

    return (
        select(
            func.count(AssessmentAttempt.official_score),
            func.avg(AssessmentAttempt.official_score),
            func.min(AssessmentAttempt.official_score),
            func.max(AssessmentAttempt.official_score),
        )
        .join(Exam, Exam.id == AssessmentAttempt.exam_id)
        .where(
            Exam.exam_template_id == exam_template_id,
            AssessmentAttempt.status.in_(ELIGIBLE_STATUSES),
            AssessmentAttempt.official_score.is_not(None),
        )
    )


def _as_decimal(value: object) -> Decimal:
    """Return a database aggregate as ``Decimal`` without losing precision.

    PostgreSQL returns ``Decimal`` for ``NUMERIC`` aggregates. SQLite has no
    decimal type and returns ``float``, so the value is converted through its
    string form rather than by ``Decimal(float)``, which would bake in the binary
    representation error. This is a driver accommodation, not a rounding rule:
    the value is never quantized or truncated.
    """

    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def load_exam_score_statistics(db: Session, exam_id: int) -> ExamScoreStatistics:
    """Return the AI-FR-04 score statistics for one exam.

    An attempt contributes only when its status is one of ``ELIGIBLE_STATUSES``
    and its ``official_score`` is not NULL. When nothing qualifies, the result is
    ``empty`` with a zero count: no statistics are fabricated and no missing score
    is read as zero.
    """

    row = db.execute(build_exam_score_statistics_query(exam_id)).one()
    count, average, minimum, maximum = row

    if not count:
        return ExamScoreStatistics(
            state=EMPTY_STATE,
            eligible_finalized_score_count=0,
        )

    return ExamScoreStatistics(
        state=AVAILABLE_STATE,
        eligible_finalized_score_count=count,
        average_score=_as_decimal(average),
        minimum_score=_as_decimal(minimum),
        maximum_score=_as_decimal(maximum),
    )


def load_exam_template_score_statistics(
    db: Session, exam_template_id: int
) -> ExamScoreStatistics:
    """Return finalized score statistics across every exam using a template."""

    if (
        isinstance(exam_template_id, bool)
        or not isinstance(exam_template_id, int)
        or exam_template_id <= 0
    ):
        raise ValueError("exam_template_id must be a positive integer")
    row = db.execute(
        build_exam_template_score_statistics_query(exam_template_id)
    ).one()
    count, average, minimum, maximum = row
    if not count:
        return ExamScoreStatistics(
            state=EMPTY_STATE,
            eligible_finalized_score_count=0,
        )
    return ExamScoreStatistics(
        state=AVAILABLE_STATE,
        eligible_finalized_score_count=count,
        average_score=_as_decimal(average),
        minimum_score=_as_decimal(minimum),
        maximum_score=_as_decimal(maximum),
    )
