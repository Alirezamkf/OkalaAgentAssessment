"""Focused Technical Team authentication tests (Issue #250)."""

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.password import hash_password
from app.models.hr_user import HRUser
from app.models.technical_user import TechnicalUser
from app.schemas.staff_auth import StaffLoginContext, StaffLoginRequest
from app.services.staff_authentication_errors import HRAuthenticationError
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    TechnicalUsernameTakenError,
    authenticate_technical,
    provision_technical_user,
)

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
            "profile_image_reference VARCHAR(500), role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, "
            "display_name VARCHAR(255) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "technical_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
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


def make_technical(db: Session, username: str = "tech.one") -> TechnicalUser:
    user = provision_technical_user(
        db,
        username=username,
        password=PASSWORD,
        display_name="Tech One",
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
        profile_image_reference=None,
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


def test_valid_credentials_authenticate_and_issue_one_session(db: Session) -> None:
    make_technical(db)

    response = authenticate_technical(db, login("tech.one"))
    db.commit()

    assert response.identity.identity_type.value == "TECHNICAL_SUPPORT"
    assert response.identity.display_name == "Tech One"
    assert response.session.token_type.value == "bearer"
    assert response.session.expires_in_seconds > 0
    assert response.session.session_token


def test_invalid_password_is_generic_failure(db: Session) -> None:
    make_technical(db)

    with pytest.raises(HRAuthenticationError) as error:
        authenticate_technical(db, login("tech.one", "wrong-password"))

    assert str(error.value) == "Invalid authentication credentials"


def test_unknown_account_is_generic_failure(db: Session) -> None:
    with pytest.raises(HRAuthenticationError) as error:
        authenticate_technical(db, login("nobody"))

    assert str(error.value) == "Invalid authentication credentials"


def test_unknown_and_wrong_password_are_indistinguishable(db: Session) -> None:
    make_technical(db)

    with pytest.raises(HRAuthenticationError) as unknown:
        authenticate_technical(db, login("nobody"))
    with pytest.raises(HRAuthenticationError) as wrong:
        authenticate_technical(db, login("tech.one", "wrong-password"))

    assert str(unknown.value) == str(wrong.value)


def test_failed_authentication_issues_no_session(db: Session) -> None:
    make_technical(db)

    with pytest.raises(HRAuthenticationError):
        authenticate_technical(db, login("tech.one", "wrong-password"))

    count = db.execute(
        text("SELECT COUNT(*) FROM technical_sessions")
    ).scalar_one()
    assert count == 0


def test_hr_account_cannot_authenticate_as_technical(db: Session) -> None:
    make_hr(db, "shared.name")

    with pytest.raises(HRAuthenticationError):
        authenticate_technical(db, login("shared.name"))


def test_hr_username_collision_is_rejected_at_provisioning(db: Session) -> None:
    make_hr(db, "shared.name")

    with pytest.raises(TechnicalUsernameConflictError):
        provision_technical_user(
            db,
            username="shared.name",
            password=PASSWORD,
            display_name="Tech",
        )


def test_duplicate_technical_username_is_rejected(db: Session) -> None:
    make_technical(db, "tech.one")

    with pytest.raises(TechnicalUsernameTakenError):
        provision_technical_user(
            db,
            username="tech.one",
            password=PASSWORD,
            display_name="Tech Two",
        )


def test_provisioning_stores_only_a_hash(db: Session) -> None:
    user = make_technical(db)

    assert user.password_hash != PASSWORD
    assert user.password_hash.startswith("$argon2id$")


def test_login_context_does_not_change_resolved_identity(db: Session) -> None:
    make_technical(db)

    for context in StaffLoginContext:
        response = authenticate_technical(
            db,
            StaffLoginRequest(
                username="tech.one", password=PASSWORD, login_context=context
            ),
        )
        db.rollback()
        assert response.identity.identity_type.value == "TECHNICAL_SUPPORT"
