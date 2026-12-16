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

@router.get('/exams')
def telegram_list_exams(user: User = Depends(get_telegram_staff_user), db: Session = Depends(get_db)) -> dict[str, list[dict[str, object]]]:
    if user.role not in {'HR', 'HRAdmin', 'HRManagement'}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Forbidden')
    from app.models.exam import Exam
    exams = db.scalars(select(Exam).order_by(Exam.id.desc())).all()
    return {'items': [{'id': e.id, 'name': e.name, 'status': e.status.value} for e in exams]}

@router.post('/exams/{exam_id}/invitations', status_code=status.HTTP_201_CREATED)
def telegram_create_invitation(exam_id: int, request: CandidateInvitationRequest, user: User = Depends(get_telegram_staff_user), db: Session = Depends(get_db)) -> CandidateInvitationResponse:
    if user.role not in {'HR', 'HRAdmin', 'HRManagement'}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Forbidden')
    if request.exam_id != exam_id:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Exam id mismatch')
    exam = db.get(Exam, exam_id)
    if exam is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Exam not found')
    try:
        result = register_candidate_for_exam(db, request=request, expires_at=exam.available_until)
        db.commit()
        return result
    except ExamNotFoundError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='Exam not found') from None
    except (InvalidQuestionSelectionError, CandidateIdentityConflictError, ValueError):
        db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail='Candidate registration rejected') from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail='Candidate registration failed') from None
