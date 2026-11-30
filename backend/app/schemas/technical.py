"""Strict response contracts for Technical Team operational routes (Issue #250).

These models contain only fixed, non-sensitive operational fields. They cannot
carry candidate data, exam content, answer keys, recordings, HR reports, HR
decisions, or free-form log text, so an endpoint using them cannot leak those
categories even if its implementation changes later.
"""

from typing import Literal

from app.schemas.base import StrictModel


class TechnicalHealthResponse(StrictModel):
    """Service health status safe for Technical Team consumption."""

    status: Literal["healthy"]
    service: Literal["backend"]


class TechnicalDiagnosticsResponse(StrictModel):
    """Bounded, non-sensitive operational diagnostics.

    Only fixed status fields are exposed. There are no free-form strings, no
    database identifiers, no counts of candidate or exam records, and no log
    content, so no sensitive information can be returned through this contract.
    """

    service: Literal["backend"]
    status: Literal["healthy"]
    diagnostics_scope: Literal["operational"]
