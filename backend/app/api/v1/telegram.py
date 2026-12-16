"""Narrow Telegram-only staff endpoints authenticated by permanent staff keys."""

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.dependencies.telegram_auth import get_telegram_staff_user
from app.database.connection import get_db
from app.models.exam_template import ExamTemplate
from app.models.user import User

router = APIRouter(prefix="/api/v1/telegram", tags=["telegram"])


@router.get("/me")
def telegram_identity(user: User = Depends(get_telegram_staff_user)) -> dict[str, object]:
    """Return only the authenticated staff identity and authoritative role."""
    return {
        "user_id": user.id,
        "username": user.username,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "role": user.role,
    }


@router.get("/exam-templates")
def telegram_exam_templates(
    user: User = Depends(get_telegram_staff_user),
    db: Session = Depends(get_db),
) -> dict[str, list[dict[str, object]]]:
    """List reusable templates to authenticated HR staff only."""
    if user.role not in {"HR", "HRAdmin", "HRManagement"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Forbidden")

    templates = db.scalars(
        select(ExamTemplate).order_by(ExamTemplate.name.asc(), ExamTemplate.id.asc())
    ).all()
    return {
        "items": [{"id": item.id, "name": item.name} for item in templates]
    }
