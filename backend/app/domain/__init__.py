"""Shared backend domain values independent of persistence and API layers."""

from app.domain.hr_roles import HRRole
from app.domain.reporting_category import ReportingCategory

__all__ = ["HRRole", "ReportingCategory"]
