"""Cross-role username uniqueness and concurrency tests (Issue #245).

The deterministic cases run on isolated SQLite. The real race test needs
PostgreSQL and runs only when ISSUE245_TEST_POSTGRES_URL is provided by a
disposable test database; it is skipped otherwise.
"""

import os
import threading

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.services.hr_role_resolution import assign_hr_role
from app.services.staff_username import (
    StaffUsernameConflictError,
    reserve_staff_username,
)
from app.services.technical_authentication import (
    TechnicalUsernameConflictError,
    provision_technical_user,
)
from app.domain.hr_roles import HRRole
from app.models.hr_user import HRUser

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
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, "
            "display_name VARCHAR(255) NOT NULL, profile_image_reference VARCHAR(500))"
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


def make_hr(db: Session, username: str) -> HRUser:
    user = HRUser(
        username=username,
        password_hash="hash",
        first_name="H",
        last_name="R",
        position="Recruiter",
    )
    db.add(user)
    db.flush()
    reserve_staff_username(db, username=username, owner="HR", hr_user_id=user.id)
    assign_hr_role(db, user.id, HRRole.HR)
    db.commit()
    return user


def test_technical_provisioning_rejects_hr_username(db: Session) -> None:
    make_hr(db, "shared.name")
    with pytest.raises(TechnicalUsernameConflictError):
        provision_technical_user(
            db, username="shared.name", password=PASSWORD, display_name="Tech"
        )
    db.rollback()
    assert db.scalar(text("SELECT COUNT(*) FROM technical_users")) == 0


def test_second_reservation_is_rejected(db: Session) -> None:
    reserve_staff_username(db, username="claimed", owner="HR", hr_user_id=1)
    db.commit()
    with pytest.raises(StaffUsernameConflictError):
        reserve_staff_username(
            db, username="CLAIMED", owner="TECHNICAL_SUPPORT", technical_user_id=1
        )
    db.rollback()


def test_failed_reservation_leaves_no_orphan(db: Session) -> None:
    make_hr(db, "taken")
    before = db.scalar(text("SELECT COUNT(*) FROM staff_username_reservations"))
    with pytest.raises(TechnicalUsernameConflictError):
        provision_technical_user(
            db, username="taken", password=PASSWORD, display_name="Tech"
        )
    db.rollback()
    assert db.scalar(text("SELECT COUNT(*) FROM staff_username_reservations")) == before


POSTGRES_URL = os.getenv("ISSUE245_TEST_POSTGRES_URL")


@pytest.mark.skipif(not POSTGRES_URL, reason="disposable PostgreSQL URL not provided")
@pytest.mark.parametrize("hr_first", [True, False])
def test_concurrent_hr_and_technical_provisioning_has_one_winner(hr_first: bool) -> None:
    """Two stores race for one username; the database allows only one winner."""

    engine = create_engine(POSTGRES_URL, pool_size=5, max_overflow=0)
    username = f"race_{'hr' if hr_first else 'tech'}_{os.getpid()}"
    with engine.begin() as connection:
        for table in (
            "staff_username_reservations",
            "technical_users",
            "hr_users",
        ):
            connection.execute(
                text(f"DELETE FROM {table} WHERE username = :u"), {"u": username}
            )

    outcomes: list[str] = []
    barrier = threading.Barrier(2)

    def create_hr() -> None:
        session = Session(engine)
        try:
            barrier.wait()
            user = HRUser(
                username=username,
                password_hash="hash",
                first_name="H",
                last_name="R",
                position="Recruiter",
            )
            session.add(user)
            session.flush()
            reserve_staff_username(
                session, username=username, owner="HR", hr_user_id=user.id
            )
            assign_hr_role(session, user.id, HRRole.HR)
            session.commit()
            outcomes.append("hr")
        except Exception:
            session.rollback()
            outcomes.append("hr_failed")
        finally:
            session.close()

    def create_technical() -> None:
        session = Session(engine)
        try:
            barrier.wait()
            provision_technical_user(
                session, username=username, password=PASSWORD, display_name="Tech"
            )
            session.commit()
            outcomes.append("technical")
        except Exception:
            session.rollback()
            outcomes.append("technical_failed")
        finally:
            session.close()

    first, second = (create_hr, create_technical) if hr_first else (create_technical, create_hr)
    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)
    engine.dispose()

    assert not t1.is_alive() and not t2.is_alive()
    assert sorted(outcomes) in (
        ["hr", "technical_failed"],
        ["hr_failed", "technical"],
    ), outcomes

    check = create_engine(POSTGRES_URL)
    with check.connect() as connection:
        hr_count = connection.execute(
            text("SELECT COUNT(*) FROM hr_users WHERE username = :u"), {"u": username}
        ).scalar()
        tech_count = connection.execute(
            text("SELECT COUNT(*) FROM technical_users WHERE username = :u"),
            {"u": username},
        ).scalar()
        reservation_count = connection.execute(
            text("SELECT COUNT(*) FROM staff_username_reservations WHERE username = :u"),
            {"u": username},
        ).scalar()
    check.dispose()
    assert (hr_count, tech_count, reservation_count) in ((1, 0, 1), (0, 1, 1))
