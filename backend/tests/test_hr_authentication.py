"""Focused HR authentication service tests (Issue #82)."""

import logging

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.password import hash_password
from app.models.hr_session import HRSession
from app.models.hr_user import HRUser
from app.models.hr_user_role import HRRole, HRUserRole
from app.schemas.staff_auth import (
    HRStaffIdentity,
    StaffAuthenticationResponse,
    StaffIdentityType,
    StaffLoginContext,
    StaffLoginRequest,
)
from app.services.hr_authentication import authenticate_hr
from app.services.hr_session import HRAuthenticationError, validate_session


PASSWORD = "a-very-strong-password"


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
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
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "hr_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_hr(db, user_id=1, username="hr.user", password=PASSWORD, role=HRRole.HR):
    user = HRUser(
        id=user_id,
        username=username,
        password_hash=hash_password(password) if password is not None else "bad",
        first_name="Sara",
        last_name="Ahmadi",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    if role is not None:
        db.add(HRUserRole(hr_user_id=user.id, role=role))
        db.flush()
    return user


def login(username="hr.user", password=PASSWORD, context=StaffLoginContext.HR_PORTAL):
    return StaffLoginRequest(
        username=username, password=password, login_context=context
    )


def test_valid_credentials_authenticate_and_return_issue81_response(db):
    make_hr(db, role=HRRole.HR_ADMIN)
    response = authenticate_hr(db, login())
    assert isinstance(response, StaffAuthenticationResponse)
    assert isinstance(response.identity, HRStaffIdentity)
    assert response.identity.identity_type is StaffIdentityType.HR
    assert response.identity.hr_role is HRRole.HR_ADMIN
    assert response.identity.display_name == "Sara Ahmadi"
    assert response.session.token_type.value == "bearer"
    assert response.session.expires_in_seconds > 0
    assert response.session.issued_at.tzinfo is not None


def test_successful_login_issues_one_persistent_session(db):
    user = make_hr(db)
    response = authenticate_hr(db, login())
    sessions = list(db.scalars(select(HRSession)))
    assert len(sessions) == 1
    assert sessions[0].hr_user_id == user.id
    assert validate_session(db, response.session.session_token).hr_user.id == user.id


def test_role_is_resolved_from_persisted_data_not_client(db):
    make_hr(db, role=HRRole.HR_MANAGEMENT)
    response = authenticate_hr(db, login())
    assert response.identity.hr_role is HRRole.HR_MANAGEMENT


@pytest.mark.parametrize("context", list(StaffLoginContext))
def test_login_context_is_only_a_routing_hint(db, context):
    make_hr(db, role=HRRole.HR)
    response = authenticate_hr(db, login(context=context))
    assert response.identity.hr_role is HRRole.HR


def test_unknown_username_and_wrong_password_share_generic_error(db):
    make_hr(db)
    with pytest.raises(HRAuthenticationError) as unknown:
        authenticate_hr(db, login(username="does.not.exist"))
    with pytest.raises(HRAuthenticationError) as wrong:
        authenticate_hr(db, login(password="wrong-password"))
    assert str(unknown.value) == str(wrong.value)
    assert "exist" not in str(unknown.value).lower()


def test_no_session_is_issued_on_failed_authentication(db):
    make_hr(db)
    with pytest.raises(HRAuthenticationError):
        authenticate_hr(db, login(password="wrong"))
    assert db.scalar(select(HRSession)) is None


@pytest.mark.parametrize(
    "stored_hash",
    ["not-a-hash", "$argon2i$v=19$m=8,t=1,p=1$c2FsdA$ZGlnZXN0", ""],
)
def test_unsupported_stored_hash_fails_closed(db, stored_hash):
    user = make_hr(db, role=None)
    user.password_hash = stored_hash
    db.flush()
    with pytest.raises(HRAuthenticationError):
        authenticate_hr(db, login())


@pytest.mark.parametrize("role", [None, HRRole])
def test_missing_or_invalid_role_fails_closed(db, role):
    user = make_hr(db, role=None)
    if role is HRRole:
        db.execute(text("DROP TABLE hr_user_roles"))
        db.execute(
            text(
                "CREATE TABLE hr_user_roles ("
                "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL)"
            )
        )
        db.execute(
            text("INSERT INTO hr_user_roles (hr_user_id, role) VALUES (:id, 'Bogus')"),
            {"id": user.id},
        )
        db.flush()
    with pytest.raises(HRAuthenticationError):
        authenticate_hr(db, login())
    assert db.scalar(select(HRSession)) is None


def test_credentials_and_tokens_are_not_logged(db, caplog):
    make_hr(db)
    with caplog.at_level(logging.DEBUG):
        response = authenticate_hr(db, login())
    output = caplog.text
    assert PASSWORD not in output
    assert response.session.session_token not in output
