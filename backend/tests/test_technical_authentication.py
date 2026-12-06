"""Technical Support provisioning and login use users and user_sessions."""

import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password
from app.models.hr_user import HRUser
from app.models.user_session import UserSession
from app.schemas.staff_auth import StaffLoginContext, StaffLoginRequest
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    TechnicalUsernameTakenError,
    authenticate_technical,
    provision_technical_user,
)
from app.services.user_session import revoke_session, validate_user_session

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
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE staff_username_reservations ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL, "
            "normalized_username VARCHAR(100) NOT NULL UNIQUE, owner VARCHAR(20) NOT NULL, "
            "hr_user_id INTEGER, technical_user_id INTEGER)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_technical(db: Session, username: str = "tech.one") -> HRUser:
    user = provision_technical_user(
        db,
        username=username,
        password=PASSWORD,
        display_name="Tech One",
        profile_image_reference="images/tech.png",
    )
    db.commit()
    return user


def make_hr(db: Session, username: str = "hr.one") -> HRUser:
    user = HRUser(
        username=username,
        password_hash=hash_password(PASSWORD),
        first_name="Hr",
        last_name="One",
        position="Recruiter",
        role="HR",
    )
    db.add(user)
    db.commit()
    return user


def login(username: str, password: str = PASSWORD) -> StaffLoginRequest:
    return StaffLoginRequest(
        username=username,
        password=password,
        login_context=StaffLoginContext.HR_PORTAL,
    )


def test_provisioning_preserves_technical_fields_in_users(db: Session) -> None:
    user = make_technical(db)
    tables = inspect(db.get_bind()).get_table_names()
    assert user.role == "TechnicalSupport"
    assert user.position == "Technical Support"
    assert user.display_name == "Tech One"
    assert user.first_name == "Tech One"
    assert user.profile_image_reference == "images/tech.png"
    assert user.password_hash.startswith("$argon2id$")
    assert db.scalar(text("SELECT COUNT(*) FROM users")) == 1
    assert "technical_users" not in tables
    assert "technical_sessions" not in tables


def test_technical_login_issues_and_validates_shared_session(db: Session) -> None:
    user = make_technical(db)
    response = authenticate_technical(db, login("tech.one"))
    db.commit()

    assert response.identity.identity_type.value == "TECHNICAL_SUPPORT"
    assert response.identity.display_name == "Tech One"
    assert response.identity.profile_image_reference == "images/tech.png"
    assert db.scalar(select(UserSession)).user_id == user.id
    authenticated = validate_user_session(db, response.session.session_token)
    assert authenticated.user.id == user.id
    assert authenticated.role == "TechnicalSupport"


def test_shared_revoke_prevents_reuse_of_technical_session(db: Session) -> None:
    make_technical(db)
    response = authenticate_technical(db, login("tech.one"))
    db.commit()
    revoke_session(db, response.session.session_token)
    db.commit()
    with pytest.raises(HRAuthenticationError):
        validate_user_session(db, response.session.session_token)


def test_unknown_and_wrong_password_fail_generically_without_sessions(db: Session) -> None:
    make_technical(db)
    with pytest.raises(HRAuthenticationError) as unknown:
        authenticate_technical(db, login("nobody"))
    with pytest.raises(HRAuthenticationError) as wrong:
        authenticate_technical(db, login("tech.one", "wrong-password"))
    assert str(unknown.value) == str(wrong.value) == "Invalid authentication credentials"
    assert db.scalar(select(UserSession)) is None


def test_hr_role_does_not_authenticate_through_technical_flow(db: Session) -> None:
    make_hr(db, "shared.name")
    with pytest.raises(HRAuthenticationError):
        authenticate_technical(db, login("shared.name"))


def test_username_conflicts_and_duplicates_remain_rejected(db: Session) -> None:
    make_hr(db, "shared.name")
    with pytest.raises(TechnicalUsernameConflictError):
        provision_technical_user(
            db, username="shared.name", password=PASSWORD, display_name="Tech"
        )
    make_technical(db)
    with pytest.raises(TechnicalUsernameTakenError):
        provision_technical_user(
            db, username="tech.one", password=PASSWORD, display_name="Other"
        )
