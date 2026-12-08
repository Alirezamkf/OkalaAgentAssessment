"""Focused persistent HR session tests (Issue #82)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.core.config import load_hr_session_lifetime_seconds
from app.core.security import token_digest
from app.models.user_session import UserSession
from app.models.hr_user import HRUser
from app.domain.hr_roles import HRRole
from app.services.user_session import (
    HRAuthenticationError,
    generate_session_token,
    is_well_formed_token,
    issue_session,
    revoke_session,
    validate_session,
)


def test_model_relationship_and_foreign_key_are_generic_user_links():
    assert UserSession.user.property.back_populates == "sessions"
    assert HRUser.sessions.property.back_populates == "user"
    assert next(iter(UserSession.__table__.c.user_id.foreign_keys)).target_fullname == "users.id"
    assert "ix_user_sessions_user_id" in {
        index.name for index in UserSession.__table__.indexes
    }


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), profile_image_reference VARCHAR(500), "
            "role VARCHAR(32), is_system_account BOOLEAN NOT NULL DEFAULT 0)"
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


def make_hr(db, user_id=1, username="hr.user"):
    user = HRUser(
        id=user_id,
        username=username,
        password_hash="hash",
        first_name="Test",
        last_name="HR",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    return user


def assign_role(db, user_id, role=HRRole.HR):
    user = db.get(HRUser, user_id)
    user.role = role.value
    db.flush()


def test_generated_token_is_opaque_and_well_formed():
    token = generate_session_token()
    assert is_well_formed_token(token)
    assert len(token) >= 32
    assert not token.startswith("ey")
    assert generate_session_token() != token


@pytest.mark.parametrize("token", [None, "", 123, "has space", "bad!token", "x" * 513])
def test_malformed_tokens_are_rejected(token):
    assert is_well_formed_token(token) is False


def test_issue_session_persists_only_digest_and_returns_raw_token_once(db):
    user = make_hr(db)
    issued = issue_session(db, user.id, lifetime_seconds=900)

    stored = db.scalar(select(UserSession))
    assert stored.token_digest == token_digest(issued.raw_token)
    assert stored.token_digest != issued.raw_token
    assert issued.raw_token not in [c for c in stored.__dict__.values()]
    assert stored.user_id == user.id
    assert stored.revoked_at is None
    row = db.execute(text("SELECT token_digest FROM user_sessions")).scalar_one()
    assert row == token_digest(issued.raw_token)


def test_session_timestamps_are_timezone_aware(db):
    user = make_hr(db)
    issued = issue_session(db, user.id, lifetime_seconds=600)
    assert issued.session.issued_at.tzinfo is not None
    assert issued.session.expires_at.tzinfo is not None
    assert issued.session.expires_at - issued.session.issued_at == timedelta(
        seconds=600
    )


@pytest.mark.parametrize("bad_lifetime", [0, -1, True, "900", 1.5])
def test_invalid_lifetime_is_rejected(db, bad_lifetime):
    user = make_hr(db)
    with pytest.raises(ValueError):
        issue_session(db, user.id, lifetime_seconds=bad_lifetime)


def test_default_lifetime_is_900_seconds(db):
    user = make_hr(db)
    issued = issue_session(db, user.id)
    assert issued.session.issued_at.tzinfo is not None
    assert issued.session.expires_at.tzinfo is not None
    assert issued.session.expires_at - issued.session.issued_at == timedelta(
        seconds=900
    )


def test_none_lifetime_uses_validated_configuration(db, monkeypatch):
    user = make_hr(db)
    monkeypatch.setattr(
        "app.services.user_session.load_hr_session_lifetime_seconds", lambda: 120
    )
    issued = issue_session(db, user.id)
    assert issued.session.expires_at - issued.session.issued_at == timedelta(
        seconds=120
    )


def test_config_lifetime_is_positive_and_validated():
    assert load_hr_session_lifetime_seconds({}) > 0
    assert load_hr_session_lifetime_seconds({"HR_SESSION_LIFETIME_SECONDS": "42"}) == 42
    for bad in ("0", "-5", "abc"):
        with pytest.raises(ValueError):
            load_hr_session_lifetime_seconds(
                {"HR_SESSION_LIFETIME_SECONDS": bad}
            )


def test_valid_session_resolves_trusted_identity_and_role(db):
    user = make_hr(db)
    assign_role(db, user.id, HRRole.HR_ADMIN)
    issued = issue_session(db, user.id, lifetime_seconds=900)

    authenticated = validate_session(db, issued.raw_token)
    assert authenticated.hr_user.id == user.id
    assert authenticated.role is HRRole.HR_ADMIN
    assert authenticated.session.id == issued.session.id


def test_unknown_token_is_rejected(db):
    with pytest.raises(HRAuthenticationError):
        validate_session(db, generate_session_token())


def test_expired_session_is_rejected(db):
    user = make_hr(db)
    assign_role(db, user.id)
    issued = issue_session(db, user.id, lifetime_seconds=900)
    # Force expiry by moving the stored expiry into the past.
    issued.session.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()
    with pytest.raises(HRAuthenticationError):
        validate_session(db, issued.raw_token)


def test_revoked_session_is_rejected(db):
    user = make_hr(db)
    assign_role(db, user.id)
    issued = issue_session(db, user.id, lifetime_seconds=900)
    revoke_session(db, issued.raw_token)
    assert issued.session.revoked_at is not None
    assert issued.session.revoked_at.tzinfo is not None
    with pytest.raises(HRAuthenticationError):
        validate_session(db, issued.raw_token)


def test_missing_hr_user_is_rejected(db):
    issued = issue_session(db, 999, lifetime_seconds=900)
    with pytest.raises(HRAuthenticationError):
        validate_session(db, issued.raw_token)


def test_missing_role_is_rejected(db):
    user = make_hr(db)
    issued = issue_session(db, user.id, lifetime_seconds=900)
    with pytest.raises(HRAuthenticationError):
        validate_session(db, issued.raw_token)


def test_invalid_role_value_is_rejected(db):
    user = make_hr(db)
    # Simulate a corrupt persisted value that the application never writes; the
    # resolver must still fail closed instead of authenticating the account.
    db.execute(text("PRAGMA ignore_check_constraints = ON"))
    db.execute(
        text("UPDATE users SET role = 'NotARole' WHERE id = :id"),
        {"id": user.id},
    )
    db.execute(text("PRAGMA ignore_check_constraints = OFF"))
    db.flush()
    issued = issue_session(db, user.id, lifetime_seconds=900)
    with pytest.raises(HRAuthenticationError):
        validate_session(db, issued.raw_token)


def test_revoke_unknown_token_is_a_noop(db):
    revoke_session(db, generate_session_token())
    assert db.scalar(select(UserSession)) is None


