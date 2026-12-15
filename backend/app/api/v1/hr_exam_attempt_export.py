"""Authenticated HR endpoint for exporting exam attempts as an Excel workbook."""

from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, status
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.models.assessment_attempt import AttemptStatus, HRDecision
from app.schemas.exam_attempt_listing import RecordingCompleteness
from app.services.exam_attempt_export import (
    ExamAttemptListingNotFoundError,
    ExportAttemptItem,
    prepare_exam_attempt_export,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1", tags=["HR exam attempt export"])

EXCEL_CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)

ATTEMPT_COLUMNS = (
    "Attempt ID",
    "Candidate ID",
    "First Name",
    "Last Name",
    "Email",
    "Phone",
    "Attempt Status",
    "Started At (Asia/Tehran)",
    "Completed At (Asia/Tehran)",
    "Net Duration (seconds)",
    "Official Score",
    "Maximum Score",
    "Recording Completeness",
    "Total Event Count",
    "TabHidden Count",
    "TabVisible Count",
    "CopyAttempt Count",
    "PasteAttempt Count",
    "Idle Count",
    "HR Decision",
    "HR Decided By User ID",
    "HR Decided By First Name",
    "HR Decided By Last Name",
    "HR Decision Updated At (Asia/Tehran)",
)
EVENT_COLUMNS = (
    "Attempt ID",
    "Event Type",
    "Occurred At (Asia/Tehran)",
    "Duration (seconds)",
)


def _excel_datetime(value):
    """Excel has no timezone-aware datetime cell type; retain Tehran wall time."""
    return value.replace(tzinfo=None) if value is not None else None


def _set_cell(cell, value) -> None:
    """Write text as a literal string to prevent spreadsheet formula injection."""
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"


def _attempt_values(item: ExportAttemptItem) -> tuple:
    administrator = item.hr_decided_by
    return (
        item.attempt_id,
        item.candidate_id,
        item.first_name,
        item.last_name,
        item.email,
        item.phone,
        item.status.value,
        _excel_datetime(item.started_at),
        _excel_datetime(item.completed_at),
        item.net_duration_seconds,
        item.official_score,
        item.max_score,
        item.recording_completeness.value,
        item.total_event_count,
        item.tab_hidden_count,
        item.tab_visible_count,
        item.copy_attempt_count,
        item.paste_attempt_count,
        item.idle_count,
        item.hr_decision.value,
        administrator.user_id if administrator else None,
        administrator.first_name if administrator else None,
        administrator.last_name if administrator else None,
        _excel_datetime(item.hr_decision_updated_at),
    )


def _build_workbook(items: tuple[ExportAttemptItem, ...]) -> bytes:
    workbook = Workbook()
    attempts_sheet = workbook.active
    attempts_sheet.title = "Attempts"
    events_sheet = workbook.create_sheet("Events")

    header_fill = PatternFill(fill_type="solid", fgColor="D9EAF7")
    for sheet, columns in (
        (attempts_sheet, ATTEMPT_COLUMNS),
        (events_sheet, EVENT_COLUMNS),
    ):
        sheet.append(columns)
        for cell in sheet[1]:
            cell.font = Font(bold=True)
            cell.fill = header_fill
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

    for item in items:
        values = _attempt_values(item)
        attempts_sheet.append([None] * len(values))
        row = attempts_sheet.max_row
        for column, value in enumerate(values, start=1):
            _set_cell(attempts_sheet.cell(row=row, column=column), value)

        for event in item.events:
            values = (
                item.attempt_id,
                event.event_type.value,
                _excel_datetime(event.occurred_at),
                event.duration_seconds,
            )
            events_sheet.append([None] * len(values))
            row = events_sheet.max_row
            for column, value in enumerate(values, start=1):
                _set_cell(events_sheet.cell(row=row, column=column), value)

    for sheet in (attempts_sheet, events_sheet):
        for column_cells in sheet.columns:
            width = min(
                max(len(str(cell.value or "")) for cell in column_cells) + 2,
                42,
            )
            sheet.column_dimensions[column_cells[0].column_letter].width = max(
                width, 12
            )

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


@router.get(
    "/hr/exams/{exam_id}/attempts/export",
    response_class=Response,
    responses={
        200: {
            "content": {EXCEL_CONTENT_TYPE: {}},
            "description": "Excel workbook containing authorized attempt data.",
        }
    },
)
def export_exam_attempts_route(
    response: Response,
    exam_id: int = Path(ge=1),
    attempt_status: AttemptStatus | None = Query(default=None, alias="status"),
    recording_completeness: RecordingCompleteness | None = Query(default=None),
    hr_decision: HRDecision | None = Query(default=None),
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Return an exam-scoped workbook using the existing HR export data service."""
    try:
        data = prepare_exam_attempt_export(
            db,
            exam_id=exam_id,
            status=attempt_status,
            recording_completeness=recording_completeness,
            hr_decision=hr_decision,
        )
        content = _build_workbook(data.attempts)
    except ExamAttemptListingNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Exam not found",
        ) from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Exam attempts could not be exported",
        ) from None
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Exam attempts could not be exported",
        ) from None

    filename = f"assessment-attempts-exam-{exam_id}.xlsx"
    response = Response(
        content=content,
        media_type=EXCEL_CONTENT_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
    return response


__all__ = ["router", "EXCEL_CONTENT_TYPE", "_build_workbook"]
