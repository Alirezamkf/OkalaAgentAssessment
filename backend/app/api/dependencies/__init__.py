"""Reusable FastAPI dependencies for protected backend routes."""

from app.api.dependencies.hr_auth import get_authenticated_hr

__all__ = ["get_authenticated_hr"]
