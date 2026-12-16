"""API tests for the authenticated HR exam-attempt listing endpoint."""

import os
from io import BytesIO
from xml.etree import ElementTree
from zipfile import ZipFile
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from app.api.dependencies.hr_auth import get_authenticated_hr  # noqa: E402
from app.api.v1 import hr_exam_attempt_listing as listing_module  # noqa: E402
from app.core.password import hash_password  # noqa: E402
from app.database.connection import get_db  # noqa: E402
from app.domain.hr_roles import HRRole  # noqa: E402
from app.main import app  # noqa: E402
from app.services.user_session import issue_session  # noqa: E402

PASSWORD = "a-very-strong-password"
URL = "/api/v1/exams/{exam_id}/attempts"
EVENT_EXPORT_URL = "/api/v1/hr/exams/{exam_id}/events/export"
ATTEMPT_EVENT_EXPORT_URL = (
    "/api/v1/hr/exams/{exam_id}/attempts/{attempt_id}/events/export"
)

DDL = (
    "CREATE TABLE users ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
    "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
    "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
    "is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32))",
    "CREATE TABLE user_sessions ("
    "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
    "user_id INTEGER NOT NULL, issued_at DATETIME NOT NULL, "
    "expires_at DATETIME NOT NULL, revoked_at DATETIME)",
    "CREATE TABLE exams ("
    "id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL UNIQUE, "
    "exam_template_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'Created', "
    "duration_minutes INTEGER NOT NULL DEFAULT 25, "
    "available_from DATETIME NOT NULL, available_until DATETIME NOT NULL)",
    "CREATE TABLE candidates ("
    "id INTEGER PRIMARY KEY, first_name VARCHAR(100) NOT NULL, "
    "last_name VARCHAR(100) NOT NULL, email VARCHAR(320), phone VARCHAR(50))",
    "CREATE TABLE assessment_attempts ("
    "id INTEGER PRIMARY KEY, exam_id INTEGER NOT NULL, "
    "candidate_id INTEGER NOT NULL, exam_invitation_id INTEGER NOT NULL, "
    "status VARCHAR(20) NOT NULL DEFAULT 'Not Started', "
    "created_at DATETIME NOT NULL, started_at DATETIME, completed_at DATETIME, "
    "deadline_at DATETIME, current_question_position INTEGER, "
    "official_score NUMERIC(10, 2), max_score NUMERIC(10, 2), "
    "hr_decision VARCHAR(20) NOT NULL DEFAULT 'Unset', "
    "hr_decided_by_id INTEGER, hr_decision_updated_at DATETIME, "
    "active_session_id_hash VARCHAR(64))",
    "CREATE TABLE attempt_events ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "event_type VARCHAR(50) NOT NULL, occurred_at DATETIME NOT NULL, "
    "duration_seconds INTEGER, event_metadata TEXT NOT NULL DEFAULT '{}')",
    # Issue #163 reads recording metadata for the completeness classification, so
    # the harness needs the table. The route contract itself is unchanged.
    "CREATE TABLE recording_metadata ("
    "id INTEGER PRIMARY KEY, attempt_id INTEGER NOT NULL, "
    "source VARCHAR(50) NOT NULL, status VARCHAR(20) NOT NULL, "
    "storage_reference VARCHAR(500))",
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as connection:
        for statement in DDL:
            connection.exec_driver_sql(statement)
    session = Session(engine, expire_on_commit=False, autoflush=False)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)


def make_user(db, username, role):
    role_value = role.value if isinstance(role, HRRole) else role
    user = __import__("app.models.user", fromlist=["User"]).User(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Recruiter" if role_value != "TechnicalSupport" else "Support",
        role=role_value,
    )
    db.add(user)
    db.commit()
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


def seed_exam(db, exam_id=100):
    db.execute(
        text(
            "INSERT INTO exams (id, name, status, duration_minutes, "
            "available_from, available_until) "
            "VALUES (:id, :name, 'Published', 25, :start, :end)"
        ),
        {
            "id": exam_id,
            "name": f"Exam {exam_id}",
            "start": "2026-03-01 09:00:00",
            "end": "2026-03-02 09:00:00",
        },
    )


def seed_candidate(db, candidate_id, first_name="Sara", last_name="Ahmadi"):
    db.execute(
        text(
            "INSERT INTO candidates (id, first_name, last_name, email, phone) "
            "VALUES (:id, :first_name, :last_name, :email, :phone)"
        ),
        {
            "id": candidate_id,
            "first_name": first_name,
            "last_name": last_name,
            "email": f"candidate{candidate_id}@example.test",
            "phone": f"+100000000{candidate_id:02d}",
        },
    )


def seed_attempt(
    db,
    attempt_id,
    candidate_id,
    status="Submitted",
    exam_id=100,
    official_score=None,
    max_score=None,
):
    db.execute(
        text(
            "INSERT INTO assessment_attempts "
            "(id, exam_id, candidate_id, exam_invitation_id, status, created_at, "
            "started_at, completed_at, official_score, max_score) "
            "VALUES (:id, :exam_id, :candidate_id, :invitation_id, :status, "
            ":created_at, :started_at, :completed_at, :official_score, :max_score)"
        ),
        {
            "id": attempt_id,
            "exam_id": exam_id,
            "candidate_id": candidate_id,
            "invitation_id": attempt_id,
            "status": status,
            "created_at": "2026-03-01 08:00:00",
            "started_at": "2026-03-01 09:00:00",
            "completed_at": "2026-03-01 09:10:00",
            "official_score": (
                None if official_score is None else float(official_score)
            ),
            "max_score": None if max_score is None else float(max_score),
        },
    )


@pytest.mark.parametrize(
    "role",
    [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT],
)
def test_all_hr_roles_can_list_attempts(client, db, role):
    headers = make_user(db, f"hr-{role.value}", role)
    seed_exam(db)
    seed_candidate(db, 1)
    seed_attempt(db, 11, 1, official_score=Decimal("8.50"),
                 max_score=Decimal("10.00"))
    db.commit()

    response = client.get(URL.format(exam_id=100), headers=headers)

    assert response.status_code == 200
    row = response.json()[0]
    assert row["attempt_id"] == 11
    assert row["candidate_id"] == 1
    assert row["first_name"] == "Sara"
    assert row["status"] == "Submitted"
    assert row["official_score"] == "8.50"
    assert row["max_score"] == "10.00"
    assert len(row) == 22
    assert not {
        "token", "token_hash", "answers", "answer_key",
        "questions", "recording", "storage_reference",
    } & set(row)


def test_listing_is_scoped_to_exam_and_empty_exam_returns_empty_list(client, db):
    headers = make_user(db, "hr-scope", HRRole.HR)
    seed_exam(db, 100)
    seed_exam(db, 200)
    seed_exam(db, 300)
    seed_candidate(db, 1)
    seed_candidate(db, 2)
    seed_attempt(db, 11, 1, exam_id=100)
    seed_attempt(db, 22, 2, exam_id=200)
    db.commit()

    scoped = client.get(URL.format(exam_id=100), headers=headers)
    other_exam = client.get(URL.format(exam_id=200), headers=headers)
    empty = client.get(URL.format(exam_id=300), headers=headers)

    assert scoped.status_code == 200
    assert [row["attempt_id"] for row in scoped.json()] == [11]
    assert other_exam.status_code == 200
    assert [row["attempt_id"] for row in other_exam.json()] == [22]
    assert empty.status_code == 200
    assert empty.json() == []


def test_event_excel_contains_every_event_for_only_the_selected_exam(client, db):
    headers = make_user(db, "hr-event-export", HRRole.HR)
    seed_exam(db, 100)
    seed_exam(db, 200)
    seed_candidate(db, 1, "Sara", "One")
    seed_candidate(db, 2, "Reza", "Two")
    seed_attempt(db, 11, 1, exam_id=100)
    seed_attempt(db, 22, 2, exam_id=200)
    db.execute(
        text(
            "INSERT INTO attempt_events "
            "(id, attempt_id, event_type, occurred_at, duration_seconds, event_metadata) "
            "VALUES (101, 11, 'TabHidden', '2026-03-01 09:01:00', 12, '{}'), "
            "(102, 11, 'RecordingGap', '2026-03-01 09:02:00', NULL, '{}'), "
            "(201, 22, 'CopyAttempt', '2026-03-01 09:03:00', 0, '{}')"
        )
    )
    db.commit()

    response = client.get(EVENT_EXPORT_URL.format(exam_id=100), headers=headers)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "exam-100-events.xlsx" in response.headers["content-disposition"]
    with ZipFile(BytesIO(response.content)) as workbook:
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows = []
    for row in sheet.findall(".//x:sheetData/x:row", namespace)[1:]:
        values = []
        for cell in row.findall("x:c", namespace):
            if cell.get("t") == "inlineStr":
                values.append("".join(cell.itertext()))
            else:
                values.append(cell.findtext("x:v", namespaces=namespace))
        rows.append(values)

    assert len(rows) == 2
    assert {row[0] for row in rows} == {"101", "102"}
    assert {row[1] for row in rows} == {"100"}
    assert {row[2] for row in rows} == {"11"}
    assert {row[3] for row in rows} == {"1"}
    assert {row[4] for row in rows} == {"Sara One"}
    assert {row[5] for row in rows} == {"TabHidden", "RecordingGap"}
    assert {row[6] for row in rows} == {
        "2026-03-01T12:31:00+03:30",
        "2026-03-01T12:32:00+03:30",
    }
    assert {row[0]: row[7] for row in rows} == {"101": "12", "102": ""}


def test_attempt_event_excel_contains_all_events_only_for_selected_candidate_and_exam(
    client, db
):
    headers = make_user(db, "hr-attempt-event-export", HRRole.HR)
    seed_exam(db, 100)
    seed_exam(db, 200)
    seed_candidate(db, 1, "Sara", "One")
    seed_candidate(db, 2, "Reza", "Two")
    seed_candidate(db, 3, "Nima", "Three")
    seed_attempt(db, 11, 1, exam_id=100)
    seed_attempt(db, 12, 2, exam_id=100)
    seed_attempt(db, 21, 3, exam_id=200)

    event_rows = [
        {
            "id": event_id,
            "attempt_id": 11,
            "event_type": ("TabHidden", "TabVisible", "CopyAttempt")[event_id % 3],
            "occurred_at": f"2026-03-01 09:{event_id % 60:02}:00",
            "duration_seconds": event_id,
            "event_metadata": '{"private":"must-not-export"}',
        }
        for event_id in range(100, 135)
    ]
    event_rows.extend(
        [
            {
                "id": 201,
                "attempt_id": 12,
                "event_type": "CopyAttempt",
                "occurred_at": "2026-03-01 10:00:00",
                "duration_seconds": 1,
                "event_metadata": "{}",
            },
            {
                "id": 301,
                "attempt_id": 21,
                "event_type": "TabHidden",
                "occurred_at": "2026-03-01 11:00:00",
                "duration_seconds": 1,
                "event_metadata": "{}",
            },
        ]
    )
    db.execute(
        text(
            "INSERT INTO attempt_events "
            "(id, attempt_id, event_type, occurred_at, duration_seconds, event_metadata) "
            "VALUES (:id, :attempt_id, :event_type, :occurred_at, "
            ":duration_seconds, :event_metadata)"
        ),
        event_rows,
    )
    db.commit()

    response = client.get(
        ATTEMPT_EVENT_EXPORT_URL.format(exam_id=100, attempt_id=11),
        headers=headers,
    )

    assert response.status_code == 200
    assert "exam-100-attempt-11-events.xlsx" in response.headers["content-disposition"]
    with ZipFile(BytesIO(response.content)) as workbook:
        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
    namespace = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    rows = []
    for row in sheet.findall(".//x:sheetData/x:row", namespace)[1:]:
        values = []
        for cell in row.findall("x:c", namespace):
            if cell.get("t") == "inlineStr":
                values.append("".join(cell.itertext()))
            else:
                values.append(cell.findtext("x:v", namespaces=namespace))
        rows.append(values)

    assert len(rows) == 35
    assert {row[0] for row in rows} == {str(event_id) for event_id in range(100, 135)}
    assert {row[1] for row in rows} == {"100"}
    assert {row[2] for row in rows} == {"11"}
    assert {row[3] for row in rows} == {"1"}
    assert {row[4] for row in rows} == {"Sara One"}
    assert {row[5] for row in rows} == {"TabHidden", "TabVisible", "CopyAttempt"}
    assert all("private" not in value for row in rows for value in row)


def test_attempt_event_export_validates_exam_attempt_pair_and_hr_access(client, db):
    seed_exam(db, 100)
    seed_exam(db, 200)
    seed_candidate(db, 1)
    seed_candidate(db, 2)
    seed_attempt(db, 11, 1, exam_id=100)
    seed_attempt(db, 21, 2, exam_id=200)
    db.commit()
    url = ATTEMPT_EVENT_EXPORT_URL.format(exam_id=100, attempt_id=11)

    assert client.get(url).status_code == 401
    technical_headers = make_user(db, "technical-attempt-export", "TechnicalSupport")
    assert client.get(url, headers=technical_headers).status_code == 401
    assert (
        client.get(
            ATTEMPT_EVENT_EXPORT_URL.format(exam_id=100, attempt_id=21),
            headers=make_user(db, "hr-wrong-attempt-pair", HRRole.HR),
        ).status_code
        == 404
    )


@pytest.mark.parametrize(
    "attempt_status",
    [
        "Not Started",
        "In Progress",
        "Submitted",
        "Timed Out",
        "Interrupted",
        "Cancelled",
    ],
)
def test_status_filter_accepts_every_supported_status(
    client, db, attempt_status
):
    headers = make_user(db, f"hr-filter-{attempt_status}", HRRole.HR)
    seed_exam(db)
    seed_candidate(db, 1)
    seed_candidate(db, 2)
    seed_attempt(db, 11, 1, status=attempt_status)
    other_status = "Submitted" if attempt_status != "Submitted" else "In Progress"
    seed_attempt(db, 12, 2, status=other_status)
    db.commit()

    response = client.get(
        URL.format(exam_id=100),
        params={"status": attempt_status},
        headers=headers,
    )

    assert response.status_code == 200
    assert [row["attempt_id"] for row in response.json()] == [11]
    assert all(row["status"] == attempt_status for row in response.json())


def test_invalid_status_is_rejected_with_422(client, db):
    headers = make_user(db, "hr-invalid-filter", HRRole.HR)
    response = client.get(
        URL.format(exam_id=100),
        params={"status": "Unknown"},
        headers=headers,
    )
    assert response.status_code == 422


def test_missing_exam_returns_404(client, db):
    headers = make_user(db, "hr-missing-exam", HRRole.HR)

    response = client.get(URL.format(exam_id=999), headers=headers)

    assert response.status_code == 404
    assert response.json() == {"detail": "Exam not found"}


@pytest.mark.parametrize("role", ["candidate", "TechnicalSupport"])
def test_candidate_and_technical_support_are_rejected(
    client, db, role, monkeypatch
):
    headers = make_user(db, f"denied-{role}", role)

    def must_not_run(*args, **kwargs):
        raise AssertionError("HR attempt listing service must not run")

    monkeypatch.setattr(listing_module, "list_exam_attempts", must_not_run)

    response = client.get(URL.format(exam_id=100), headers=headers)

    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid authentication credentials"}


def test_missing_authentication_is_rejected(client):
    response = client.get(URL.format(exam_id=100))
    assert response.status_code == 401


def test_database_failure_returns_safe_500(client, db, monkeypatch):
    headers = make_user(db, "hr-db-failure", HRRole.HR)

    def fail(*args, **kwargs):
        raise SQLAlchemyError("secret SQL and token details")

    monkeypatch.setattr(listing_module, "list_exam_attempts", fail)

    response = client.get(URL.format(exam_id=100), headers=headers)

    assert response.status_code == 500
    assert response.json() == {
        "detail": "Exam attempts could not be listed"
    }
    assert "secret SQL" not in response.text
    assert "token details" not in response.text


def test_route_delegates_filter_to_service(client, db, monkeypatch):
    headers = make_user(db, "hr-delegate", HRRole.HR)
    captured = {}

    from app.services.exam_attempt_listing import (
        AttemptEventCounts,
        AttemptListingItem,
        RecordingCompleteness,
    )
    from app.models.assessment_attempt import HRDecision
    from datetime import datetime, timezone

    def stub(
        db_session,
        *,
        exam_id,
        status=None,
        recording_completeness=None,
        hr_decision=None,
        now_fn=None,
    ):
        captured.update(
            db=db_session,
            exam_id=exam_id,
            status=status,
            recording_completeness=recording_completeness,
            hr_decision=hr_decision,
        )
        return [
            AttemptListingItem(
                attempt_id=7,
                candidate_id=8,
                first_name="Test",
                last_name="Candidate",
                email=None,
                phone=None,
                status=status,
                started_at=None,
                completed_at=None,
                net_duration_seconds=None,
                official_score=None,
                max_score=None,
                # Issue #163 fields. The route's response model still exposes only
                # the Issue #158 contract, which is what this test pins.
                recording_completeness=RecordingCompleteness.NONE,
                event_counts=AttemptEventCounts(
                    total_event_count=0,
                    tab_hidden_count=0,
                    tab_visible_count=0,
                    copy_attempt_count=0,
                    paste_attempt_count=0,
                    idle_count=0,
                ),
                hr_decision=HRDecision.UNSET,
                hr_decided_by=None,
                hr_decision_updated_at=None,
            )
        ]

    monkeypatch.setattr(listing_module, "list_exam_attempts", stub)

    response = client.get(
        URL.format(exam_id=42),
        params={"status": "In Progress"},
        headers=headers,
    )

    assert response.status_code == 200
    assert response.json()[0]["attempt_id"] == 7
    assert captured["db"] is db
    assert captured["exam_id"] == 42
    assert captured["status"].value == "In Progress"
    assert captured["recording_completeness"] is None
    assert captured["hr_decision"] is None



# Issue #164: recording/decision response fields and filters.


def seed_extended_listing_world(db):
    from app.models.assessment_attempt import HRDecision

    seed_exam(db)
    seed_candidate(db, 1)
    seed_candidate(db, 2)
    seed_candidate(db, 3)
    seed_candidate(db, 4)
    seed_attempt(db, 11, 1, status="Submitted")
    seed_attempt(db, 12, 2, status="Timed Out")
    seed_attempt(db, 13, 3, status="Interrupted")
    seed_attempt(db, 14, 4, status="Submitted")
    db.execute(
        text("INSERT INTO recording_metadata (id, attempt_id, source, status, storage_reference) "
             "VALUES (1, 11, 'webcam', 'Completed', 'private-ref'), "
             "(2, 11, 'screen', 'Completed', 'private-ref'), "
             "(3, 12, 'webcam', 'Failed', 'private-ref')")
    )
    db.execute(
        text("UPDATE assessment_attempts SET hr_decision='Accepted', "
             "hr_decided_by_id=NULL, hr_decision_updated_at='2026-03-01 10:00:00' "
             "WHERE id=11")
    )
    db.execute(
        text("UPDATE assessment_attempts SET hr_decision='Rejected', "
             "hr_decided_by_id=NULL, hr_decision_updated_at='2026-03-01 10:01:00' "
             "WHERE id=13")
    )
    db.execute(
        text("UPDATE assessment_attempts SET hr_decision='Needs Review', "
             "hr_decided_by_id=NULL, hr_decision_updated_at='2026-03-01 10:02:00' "
             "WHERE id=14")
    )
    db.execute(
        text("INSERT INTO attempt_events (id, attempt_id, event_type, occurred_at) "
             "VALUES (1, 11, 'TabHidden', '2026-03-01 09:01:00'), "
             "(2, 11, 'TabVisible', '2026-03-01 09:02:00'), "
             "(3, 11, 'CopyAttempt', '2026-03-01 09:03:00'), "
             "(4, 11, 'PasteAttempt', '2026-03-01 09:04:00'), "
             "(5, 11, 'Idle', '2026-03-01 09:05:00')")
    )
    db.commit()


def test_listing_exposes_recording_decision_and_all_event_counts(client, db):
    headers = make_user(db, "hr-extended-response", HRRole.HR)
    seed_extended_listing_world(db)

    response = client.get(URL.format(exam_id=100), headers=headers)

    assert response.status_code == 200
    rows = {row["attempt_id"]: row for row in response.json()}
    complete = rows[11]
    assert complete["recording_completeness"] == "Complete"
    assert complete["total_event_count"] == 5
    assert complete["tab_hidden_count"] == 1
    assert complete["tab_visible_count"] == 1
    assert complete["copy_attempt_count"] == 1
    assert complete["paste_attempt_count"] == 1
    assert complete["idle_count"] == 1
    assert complete["hr_decision"] == "Accepted"
    assert complete["hr_decided_by"] is None
    assert complete["hr_decision_updated_at"] is not None
    assert rows[12]["recording_completeness"] == "Incomplete"
    assert rows[12]["hr_decision"] == "Unset"
    assert rows[12]["total_event_count"] == 0
    assert rows[13]["recording_completeness"] == "None"
    assert rows[13]["hr_decision"] == "Rejected"
    assert "storage_reference" not in response.text
    assert "private-ref" not in response.text


def test_listing_returns_only_the_decision_administrators_approved_identity(client, db):
    headers = make_user(db, "hr-admin-identity", HRRole.HR)
    seed_extended_listing_world(db)
    administrator_id = db.execute(
        text("SELECT id FROM users WHERE username='hr-admin-identity'")
    ).scalar_one()
    db.execute(
        text(
            "UPDATE assessment_attempts SET hr_decided_by_id=:administrator_id "
            "WHERE id=11"
        ),
        {"administrator_id": administrator_id},
    )
    db.commit()

    response = client.get(URL.format(exam_id=100), headers=headers)

    administrator = {
        "user_id": administrator_id,
        "first_name": "Test",
        "last_name": "User",
    }
    assert response.status_code == 200
    assert response.json()[0]["hr_decided_by"] == administrator
    assert "username" not in response.json()[0]["hr_decided_by"]


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"recording_completeness": "Complete"}, [11]),
        ({"recording_completeness": "Incomplete"}, [12]),
        ({"recording_completeness": "None"}, [13, 14]),
        ({"hr_decision": "Accepted"}, [11]),
        ({"hr_decision": "Unset"}, [12]),
        ({"hr_decision": "Rejected"}, [13]),
        ({"hr_decision": "Needs Review"}, [14]),
        ({"status": "Submitted", "recording_completeness": "Complete",
          "hr_decision": "Accepted"}, [11]),
        ({"status": "Interrupted", "recording_completeness": "Complete"}, []),
    ],
)
def test_recording_and_decision_filters_compose(client, db, params, expected):
    headers = make_user(db, "hr-combined-" + str(len(params)) + str(expected), HRRole.HR)
    seed_extended_listing_world(db)

    response = client.get(URL.format(exam_id=100), params=params, headers=headers)

    assert response.status_code == 200
    assert [row["attempt_id"] for row in response.json()] == expected
def test_invalid_recording_and_decision_filters_return_422(client, db):
    headers = make_user(db, "hr-invalid-extended-filter", HRRole.HR)
    for params in ({"recording_completeness": "Partial"}, {"hr_decision": "Passed"}):
        response = client.get(URL.format(exam_id=100), params=params, headers=headers)
        assert response.status_code == 422

