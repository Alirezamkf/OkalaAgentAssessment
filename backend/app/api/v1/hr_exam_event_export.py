"""HR download endpoint for every approved persisted event of one exam."""

from io import BytesIO
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

from fastapi import APIRouter, Depends, HTTPException, Path, status
from fastapi.responses import Response
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.dependencies.hr_auth import get_authenticated_hr
from app.database.connection import get_db
from app.services.exam_attempt_export import (
    ExamAttemptListingNotFoundError,
    prepare_attempt_events_export,
    prepare_exam_attempt_export,
)
from app.services.user_session import AuthenticatedHR

router = APIRouter(prefix="/api/v1/hr", tags=["HR exam event export"])
XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _column_name(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _cell(reference: str, value: object) -> str:
    if isinstance(value, int) and not isinstance(value, bool):
        return f'<c r="{reference}" t="n"><v>{value}</v></c>'
    safe = escape("" if value is None else str(value))
    return (
        f'<c r="{reference}" t="inlineStr"><is><t xml:space="preserve">'
        f"{safe}</t></is></c>"
    )


def _events_workbook(rows: list[tuple[object, ...]]) -> bytes:
    """Create a minimal standards-compliant XLSX without extra dependencies."""
    headers = (
        "شناسه رویداد",
        "شناسه آزمون",
        "شناسه تلاش",
        "شناسه داوطلب",
        "نام داوطلب",
        "نوع رویداد",
        "زمان ثبت (Asia/Tehran)",
        "مدت (ثانیه)",
    )
    sheet_rows = [headers, *rows]
    row_xml = []
    for row_index, values in enumerate(sheet_rows, start=1):
        cells = "".join(
            _cell(f"{_column_name(column_index)}{row_index}", value)
            for column_index, value in enumerate(values, start=1)
        )
        row_xml.append(f'<row r="{row_index}">{cells}</row>')
    worksheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f'<dimension ref="A1:H{len(sheet_rows)}"/><sheetData>{"".join(row_xml)}</sheetData>'
        "</worksheet>"
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Events" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": worksheet,
    }
    buffer = BytesIO()
    with ZipFile(buffer, "w", ZIP_DEFLATED) as workbook:
        for name, content in parts.items():
            workbook.writestr(name, content)
    return buffer.getvalue()


@router.get(
    "/exams/{exam_id}/events/export",
    response_class=Response,
    status_code=status.HTTP_200_OK,
)
def export_exam_events(
    exam_id: int = Path(ge=1),
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Download all approved persisted events belonging to one exam."""
    try:
        export_data = prepare_exam_attempt_export(db, exam_id=exam_id)
        rows = [
            (
                event.event_id,
                exam_id,
                attempt.attempt_id,
                attempt.candidate_id,
                f"{attempt.first_name} {attempt.last_name}".strip(),
                event.event_type.value,
                event.occurred_at.isoformat(),
                event.duration_seconds,
            )
            for attempt in export_data.attempts
            for event in attempt.events
        ]
        content = _events_workbook(rows)
    except ExamAttemptListingNotFoundError:
        raise HTTPException(status_code=404, detail="Exam not found") from None
    except (SQLAlchemyError, ValueError):
        db.rollback()
        raise HTTPException(
            status_code=500, detail="Exam events could not be exported"
        ) from None

    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="exam-{exam_id}-events.xlsx"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/exams/{exam_id}/attempts/{attempt_id}/events/export",
    response_class=Response,
    status_code=status.HTTP_200_OK,
)
def export_attempt_events(
    exam_id: int = Path(ge=1),
    attempt_id: int = Path(ge=1),
    _actor: AuthenticatedHR = Depends(get_authenticated_hr),
    db: Session = Depends(get_db),
) -> Response:
    """Download all approved events for one attempt in the requested exam."""

    try:
        attempt = prepare_attempt_events_export(
            db, exam_id=exam_id, attempt_id=attempt_id
        )
        rows = [
            (
                event.event_id,
                attempt.exam_id,
                attempt.attempt_id,
                attempt.candidate_id,
                f"{attempt.first_name} {attempt.last_name}".strip(),
                event.event_type.value,
                event.occurred_at.isoformat(),
                event.duration_seconds,
            )
            for event in attempt.events
        ]
        content = _events_workbook(rows)
    except ExamAttemptListingNotFoundError:
        raise HTTPException(status_code=404, detail="Attempt not found") from None
    except (SQLAlchemyError, ValueError):
        db.rollback()
        raise HTTPException(
            status_code=500, detail="Attempt events could not be exported"
        ) from None

    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": (
                f'attachment; filename="exam-{exam_id}-attempt-{attempt_id}-events.xlsx"'
            ),
            "Cache-Control": "no-store",
        },
    )
