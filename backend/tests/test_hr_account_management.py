"""Focused HR account management and authorization tests (Issue #245).

These exercise the real API routes with an isolated SQLite database and the
existing #82 session services. Role and target identity always come from
persisted state; the client never supplies an actor role.
"""

import logging

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password, verify_password
from app.database.connection import get_db
from app.main import app
from app.models.hr_session import HRSession
from app.models.hr_user import HRUser
from app.models.hr_user_role import HRRole, HRUserRole
from app.models.staff_username_reservation import StaffUsernameReservation
from app.models.technical_user import TechnicalUser
from app.services.hr_session import issue_session

PASSWORD = "a-very-strong-password"


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enable_sqlite_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE hr_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE hr_user_roles ("
            "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL "
            "CHECK (role IN ('HR', 'HRAdmin', 'HRManagement')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE hr_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, hr_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, "
            "display_name VARCHAR(255) NOT NULL, profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, technical_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE staff_username_reservations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL, "
            "normalized_username VARCHAR(100) NOT NULL UNIQUE, "
            "owner VARCHAR(20) NOT NULL CHECK (owner IN ('HR', 'TECHNICAL_SUPPORT')), "
            "hr_user_id INTEGER, technical_user_id INTEGER)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def client(db):
    app.dependency_overrides[get_db] = lambda: db
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


def make_hr(db: Session, username: str, role: HRRole) -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Test",
        last_name="User",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    db.add(HRUserRole(hr_user_id=user.id, role=role))
    db.add(
        StaffUsernameReservation(
            username=username,
            normalized_username=username.casefold(),
            owner="HR",
            hr_user_id=user.id,
        )
    )
    db.commit()
    return user


def make_technical(db: Session, username: str) -> TechnicalUser:
    user = TechnicalUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        display_name="Technical User",
    )
    db.add(user)
    db.flush()
    db.add(
        StaffUsernameReservation(
            username=username,
            normalized_username=username.casefold(),
            owner="TECHNICAL_SUPPORT",
            technical_user_id=user.id,
        )
    )
    db.commit()
    return user


def auth_header(db: Session, username: str) -> dict[str, str]:
    user = db.scalar(select(HRUser).where(HRUser.username == username))
    issued = issue_session(db, user.id)
    db.commit()
    return {"Authorization": f"Bearer {issued.raw_token}"}


CREATE_PATH = "/api/v1/hr/accounts"


def create_payload(username: str = "new.hr", role: str = "HR") -> dict:
    return {
        "username": username,
        "password": PASSWORD,
        "first_name": "New",
        "last_name": "Hr",
        "position": "Recruiter",
        "role": role,
    }


def roles(db: Session) -> dict[str, str]:
    return {
        user.username: db.get(HRUserRole, user.id).role.value
        for user in db.scalars(select(HRUser))
    }


# Assessment-area permissions are unchanged: all three roles keep their role
# value in the trusted authentication response.
@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_all_hr_roles_keep_the_same_assessment_role(client, db, role) -> None:
    make_hr(db, "actor", role)
    response = client.post(
        "/api/v1/auth/staff-login",
        json={
            "username": "actor",
            "password": PASSWORD,
            "login_context": "HR_PORTAL",
        },
    )
    assert response.status_code == 200
    assert response.json()["identity"]["hr_role"] == role.value


# Account creation authorization.
def test_hr_cannot_create_hr_account(client, db) -> None:
    make_hr(db, "plain.hr", HRRole.HR)
    response = client.post(
        CREATE_PATH, json=create_payload(), headers=auth_header(db, "plain.hr")
    )
    assert response.status_code == 403
    assert db.scalar(select(HRUser).where(HRUser.username == "new.hr")) is None


@pytest.mark.parametrize("actor_role", [HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_management_roles_can_create_ordinary_hr_accounts(client, db, actor_role) -> None:
    make_hr(db, "actor", actor_role)
    response = client.post(
        CREATE_PATH, json=create_payload(), headers=auth_header(db, "actor")
    )
    assert response.status_code == 201
    assert response.json()["role"] == "HR"
    assert roles(db)["new.hr"] == "HR"


def test_hr_admin_can_create_hr_but_not_hr_admin(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    ok = client.post(
        CREATE_PATH, json=create_payload("new.hr", "HR"), headers=auth_header(db, "actor")
    )
    denied = client.post(
        CREATE_PATH,
        json=create_payload("new.admin", "HRAdmin"),
        headers=auth_header(db, "actor"),
    )
    assert ok.status_code == 201
    assert denied.status_code == 403
    assert db.scalar(select(HRUser).where(HRUser.username == "new.admin")) is None


def test_hr_management_can_create_hr_admin(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(
        CREATE_PATH,
        json=create_payload("new.admin", "HRAdmin"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 201
    assert roles(db)["new.admin"] == "HRAdmin"


def test_no_application_operation_can_create_hrmanagement(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(
        CREATE_PATH,
        json=create_payload("new.manager", "HRManagement"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 422
    assert db.scalar(select(HRUser).where(HRUser.username == "new.manager")) is None


def test_created_account_hashes_password_and_has_no_plaintext(client, db, caplog) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            CREATE_PATH, json=create_payload(), headers=auth_header(db, "actor")
        )
    assert response.status_code == 201
    created = db.scalar(select(HRUser).where(HRUser.username == "new.hr"))
    assert created.password_hash.startswith("$argon2id$")
    assert created.password_hash != PASSWORD
    assert verify_password(PASSWORD, created.password_hash)
    assert PASSWORD not in caplog.text
    assert created.password_hash not in caplog.text


def test_duplicate_hr_username_is_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    make_hr(db, "taken", HRRole.HR)
    response = client.post(
        CREATE_PATH,
        json=create_payload("taken"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 409
    assert len(list(db.scalars(select(HRUser)))) == 2


def test_technical_username_blocks_hr_creation(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    make_technical(db, "tech.only")
    response = client.post(
        CREATE_PATH,
        json=create_payload("tech.only"),
        headers=auth_header(db, "actor"),
    )
    assert response.status_code == 409
    assert db.scalar(select(HRUser).where(HRUser.username == "tech.only")) is None


def test_invalid_request_fields_are_rejected(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    payload = create_payload()
    payload.pop("first_name")
    response = client.post(CREATE_PATH, json=payload, headers=auth_header(db, "actor"))
    assert response.status_code == 422


def test_client_cannot_choose_identity_or_account_source(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    payload = create_payload()
    payload["identity_type"] = "TECHNICAL_SUPPORT"
    payload["account_source"] = "technical_users"
    response = client.post(CREATE_PATH, json=payload, headers=auth_header(db, "actor"))
    assert response.status_code == 422


def test_failed_creation_leaves_no_reservation(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_ADMIN)
    make_technical(db, "tech.only")
    before = len(list(db.scalars(select(StaffUsernameReservation))))
    client.post(
        CREATE_PATH,
        json=create_payload("tech.only"),
        headers=auth_header(db, "actor"),
    )
    assert len(list(db.scalars(select(StaffUsernameReservation)))) == before


# HRAdmin grant/revoke authorization.
def grant_path(target_id: int) -> str:
    return f"/api/v1/hr/accounts/{target_id}/grant-hr-admin"


def revoke_path(target_id: int) -> str:
    return f"/api/v1/hr/accounts/{target_id}/revoke-hr-admin"


@pytest.mark.parametrize("actor_role", [HRRole.HR, HRRole.HR_ADMIN])
def test_non_hrmanagement_cannot_grant_or_revoke(client, db, actor_role) -> None:
    actor = make_hr(db, "actor", actor_role)
    target = make_hr(db, "target", HRRole.HR_ADMIN)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 403
    assert client.post(revoke_path(target.id), headers=headers).status_code == 403
    assert roles(db)["target"] == "HRAdmin"
    assert actor.id != target.id or actor_role is not HRRole.HR_ADMIN


def test_hrmanagement_can_grant_and_revoke_hr_admin(client, db, caplog) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR)
    headers = auth_header(db, "actor")
    with caplog.at_level(logging.INFO):
        granted = client.post(grant_path(target.id), headers=headers)
        assert granted.status_code == 200
        assert roles(db)["target"] == "HRAdmin"
        revoked = client.post(revoke_path(target.id), headers=headers)
    assert revoked.status_code == 200
    assert roles(db)["target"] == "HR"
    assert "hr_admin_granted" in caplog.text
    assert "hr_admin_revoked" in caplog.text
    assert PASSWORD not in caplog.text


def test_hrmanagement_cannot_grant_or_revoke_hrmanagement(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR_MANAGEMENT)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 422
    assert client.post(revoke_path(target.id), headers=headers).status_code == 422
    assert roles(db)["target"] == "HRManagement"


def test_repeated_grant_and_revoke_are_safe(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    target = make_hr(db, "target", HRRole.HR)
    headers = auth_header(db, "actor")
    assert client.post(grant_path(target.id), headers=headers).status_code == 200
    assert client.post(grant_path(target.id), headers=headers).status_code == 200
    assert roles(db)["target"] == "HRAdmin"
    assert client.post(revoke_path(target.id), headers=headers).status_code == 200
    assert client.post(revoke_path(target.id), headers=headers).status_code == 200
    assert roles(db)["target"] == "HR"


def test_nonexistent_target_is_404(client, db) -> None:
    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    response = client.post(grant_path(999999), headers=auth_header(db, "actor"))
    assert response.status_code == 404


def test_technical_session_cannot_access_hr_management(client, db) -> None:
    make_technical(db, "tech.only")
    from app.services.technical_session import issue_session as issue_technical

    user = db.scalar(select(TechnicalUser).where(TechnicalUser.username == "tech.only"))
    issued = issue_technical(db, user.id)
    db.commit()
    headers = {"Authorization": f"Bearer {issued.raw_token}"}
    assert client.post(CREATE_PATH, json=create_payload(), headers=headers).status_code == 401


@pytest.mark.parametrize("header", [None, "Bearer malformed.token"])
def test_missing_or_invalid_session_is_rejected(client, db, header) -> None:
    headers = {"Authorization": header} if header else {}
    response = client.post(CREATE_PATH, json=create_payload(), headers=headers)
    assert response.status_code == 401


def test_expired_and_revoked_sessions_are_rejected(client, db) -> None:
    from datetime import datetime, timedelta, timezone

    make_hr(db, "actor", HRRole.HR_MANAGEMENT)
    user = db.scalar(select(HRUser).where(HRUser.username == "actor"))
    expired = issue_session(db, user.id, lifetime_seconds=1)
    expired.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    revoked = issue_session(db, user.id)
    revoked.session.revoked_at = datetime.now(timezone.utc)
    db.commit()
    for issued in (expired, revoked):
        response = client.post(
            CREATE_PATH,
            json=create_payload(),
            headers={"Authorization": f"Bearer {issued.raw_token}"},
        )
        assert response.status_code == 401


def test_hr_management_routes_do_not_expose_candidate_data(client, db) -> None:
    paths = {route.path for route in app.routes}
    assert not any(
        "candidate" in path or "answer" in path or "recording" in path
        for path in paths
        if path.startswith("/api/v1/hr")
    )
