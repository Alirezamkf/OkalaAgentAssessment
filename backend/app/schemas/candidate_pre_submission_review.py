"""Candidate-safe pre-submission review response contract (Issue #149)."""

from typing import Annotated

from pydantic import Field, StrictInt

from app.schemas.base import StrictModel

__all__ = ["CandidatePreSubmissionReviewResponse"]

StrictNonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class CandidatePreSubmissionReviewResponse(StrictModel):
    """The only information returned by the candidate review endpoint."""

    total_questions: StrictNonNegativeInt
    answered_questions: StrictNonNegativeInt
    unanswered_questions: StrictNonNegativeInt
