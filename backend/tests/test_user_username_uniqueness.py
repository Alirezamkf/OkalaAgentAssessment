"""Username uniqueness is enforced by the shared users table."""

import os
import threading

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.models.hr_user import HRUser
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    TechnicalUsernameTakenError,
    provision_technical_user,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, "
            "first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, "
            "position VARCHAR(150) NOT NULL, "
            "display_name VARCHAR(255), "
            "profile_image_reference VARCHAR(500), "
            "is_system_account BOOLEAN NOT NULL DEFAULT 0, role VARCHAR(32))"
        )
    session = Session(engine)
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _user(username: str, role: str) -> HRUser:
    return HRUser(
        username=username,
        password_hash="hash",
        first_name="Test",
        last_name="User",
        position="Support",
        role=role,
    )


def test_new_username_is_created_in_users_without_reservation_table(db: Session) -> None:
    user = provision_technical_user(
        db,
        username="  new.support  ",
        password="a-very-strong-password",
        display_name="New Support",
    )
    db.commit()

    tables = set(inspect(db.get_bind()).get_table_names())
    assert user.username == "new.support"
    assert user.role == "TechnicalSupport"
    assert "users" in tables
    assert "staff_username_reservations" not in tables


def test_same_role_duplicate_is_rejected_by_users_constraint(db: Session) -> None:
    db.add(_user("same.name", "HR"))
    db.commit()

    db.add(_user("same.name", "HR"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_different_roles_cannot_share_exact_username(db: Session) -> None:
    db.add(_user("shared.name", "HR"))
    db.commit()

    db.add(_user("shared.name", "TechnicalSupport"))
    with pytest.raises(IntegrityError):
        db.flush()
    db.rollback()


def test_technical_provisioning_translates_existing_username_conflicts(
    db: Session,
) -> None:
    db.add(_user("hr.name", "HR"))
    db.commit()
    with pytest.raises(TechnicalUsernameConflictError):
        provision_technical_user(
            db,
            username="hr.name",
            password="a-very-strong-password",
            display_name="Support",
        )

    provision_technical_user(
        db,
        username="support.name",
        password="a-very-strong-password",
        display_name="Support",
    )
    db.commit()
    with pytest.raises(TechnicalUsernameTakenError):
        provision_technical_user(
            db,
            username="support.name",
            password="a-very-strong-password",
            display_name="Other Support",
        )


def test_username_comparison_is_exact_after_surrounding_whitespace_is_trimmed(
    db: Session,
) -> None:
    first = provision_technical_user(
        db,
        username="  MixedCase  ",
        password="a-very-strong-password",
        display_name="First",
    )
    second = provision_technical_user(
        db,
        username="mixedcase",
        password="a-very-strong-password",
        display_name="Second",
    )
    db.commit()

    assert first.username == "MixedCase"
    assert second.username == "mixedcase"


POSTGRES_URL = os.getenv("USERNAME_UNIQUENESS_TEST_POSTGRES_URL")


@pytest.mark.skipif(
    not POSTGRES_URL, reason="disposable PostgreSQL URL was not provided"
)
def test_concurrent_roles_cannot_insert_same_username() -> None:
    engine = create_engine(POSTGRES_URL, pool_size=2, max_overflow=0)
    username = f"username_race_{os.getpid()}"
    with engine.begin() as connection:
        connection.execute(
            text("DELETE FROM users WHERE username = :username"),
            {"username": username},
        )

    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def insert_user(role: str) -> None:
        session = Session(engine)
        try:
            barrier.wait()
            session.add(_user(username, role))
            session.commit()
            outcomes.append("created")
        except IntegrityError:
            session.rollback()
            outcomes.append("duplicate")
        finally:
            session.close()

    threads = [
        threading.Thread(target=insert_user, args=("HR",)),
        threading.Thread(target=insert_user, args=("TechnicalSupport",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert all(not thread.is_alive() for thread in threads)
    assert sorted(outcomes) == ["created", "duplicate"]
    try:
        with engine.connect() as connection:
            count = connection.execute(
                text("SELECT COUNT(*) FROM users WHERE username = :username"),
                {"username": username},
            ).scalar_one()
        assert count == 1
    finally:
        with engine.begin() as connection:
            connection.execute(
                text("DELETE FROM users WHERE username = :username"),
                {"username": username},
            )
        engine.dispose()
