"""Focused Technical Team session tests (Issue #250)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.security import token_digest
from app.domain.technical_identity import StaffIdentityKind
from app.models.technical_user import TechnicalUser
from app.services.technical_session import (
    TechnicalAuthenticationError,
    issue_session,
    revoke_session,
    validate_session,
)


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
            "CREATE TABLE user_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def make_user(db: Session) -> TechnicalUser:
    user = TechnicalUser(
        username="tech.one",
        password_hash="not-a-real-hash",
        display_name="Tech One",
        profile_image_reference=None,
    )
    db.add(user)
    db.commit()
    return user


def test_issued_token_is_opaque_and_only_digest_is_stored(db: Session) -> None:
    user = make_user(db)

    issued = issue_session(db, user.id)
    db.commit()

    assert issued.raw_token
    assert issued.session.token_digest != issued.raw_token
    stored = db.execute(
        text("SELECT token_digest FROM technical_sessions")
    ).scalar_one()
    assert stored == issued.session.token_digest
    assert issued.raw_token not in stored


def test_valid_token_resolves_to_technical_identity(db: Session) -> None:
    user = make_user(db)
    issued = issue_session(db, user.id)
    db.commit()

    identity = validate_session(db, issued.raw_token)

    assert identity.identity_kind is StaffIdentityKind.TECHNICAL_TEAM
    assert identity.technical_user.id == user.id


@pytest.mark.parametrize("token", [None, "", "bad token!", 123, "a" * 513])
def test_malformed_tokens_are_rejected(db: Session, token) -> None:
    with pytest.raises(TechnicalAuthenticationError):
        validate_session(db, token)


def test_unknown_token_is_rejected(db: Session) -> None:
    with pytest.raises(TechnicalAuthenticationError):
        validate_session(db, "unknown-token")


def test_expired_token_is_rejected(db: Session) -> None:
    user = make_user(db)
    issued = issue_session(db, user.id, lifetime_seconds=60)
    issued.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.commit()

    with pytest.raises(TechnicalAuthenticationError):
        validate_session(db, issued.raw_token)


def test_revoked_token_is_rejected(db: Session) -> None:
    user = make_user(db)
    issued = issue_session(db, user.id)
    db.commit()

    revoke_session(db, issued.raw_token)
    db.commit()

    with pytest.raises(TechnicalAuthenticationError):
        validate_session(db, issued.raw_token)


def test_user_session_token_cannot_resolve_as_technical(db: Session) -> None:
    """A token whose digest exists only in user_sessions must not authenticate."""

    hr_token = "an-hr-only-opaque-token"
    now = datetime.now(timezone.utc)
    db.execute(
        text(
            "INSERT INTO user_sessions "
            "(token_digest, user_id, issued_at, expires_at, revoked_at) "
            "VALUES (:digest, 1, :now, :later, NULL)"
        ),
        {
            "digest": token_digest(hr_token),
            "now": now,
            "later": now + timedelta(hours=1),
        },
    )
    db.commit()

    with pytest.raises(TechnicalAuthenticationError):
        validate_session(db, hr_token)


def test_default_lifetime_is_900_seconds(db: Session) -> None:
    user = make_user(db)

    issued = issue_session(db, user.id)

    assert issued.session.issued_at.tzinfo is not None
    assert issued.session.expires_at.tzinfo is not None
    assert issued.session.expires_at - issued.session.issued_at == timedelta(
        seconds=900
    )


@pytest.mark.parametrize("lifetime", [0, -1, True, 1.5, "60"])
def test_invalid_lifetime_is_rejected(db: Session, lifetime) -> None:
    user = make_user(db)

    with pytest.raises(ValueError):
        issue_session(db, user.id, lifetime_seconds=lifetime)
