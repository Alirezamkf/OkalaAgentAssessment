""""Role persistence and fail-closed resolution through ``users.role``."""

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.base import Base
from app.domain.hr_roles import HRRole
from app.models.hr_user import HRUser
from app.services.hr_role_resolution import (
    HRManagementAssignmentError,
    HRRoleInvalidError,
    HRRoleNotAssignedError,
    assign_hr_role,
    resolve_hr_role,
    resolve_hr_role_for_user,
)


@pytest.fixture
def db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    HRUser.__table__.create(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def make_user(db: Session, role: str | None = None) -> HRUser:
    user = HRUser(
        id=db.query(HRUser).count() + 1,
        username=f"user-{id(db)}-{db.query(HRUser).count()}",
        password_hash="hash",
        first_name="Example",
        last_name="User",
        position="Recruiter",
        role=role,
    )
    db.add(user)
    db.flush()
    return user


def test_users_role_is_nullable_constrained_and_distinct_from_position(db):
    user = make_user(db, HRRole.HR.value)
    columns = {column["name"]: column for column in inspect(db.bind).get_columns("users")}

    assert columns["role"]["type"].length == 32
    assert columns["role"]["default"] is None
    assert user.position == "Recruiter"
    assert user.role == "HR"
    assert "hr_user_roles" not in Base.metadata.tables


@pytest.mark.parametrize("role", [HRRole.HR, HRRole.HR_ADMIN, HRRole.HR_MANAGEMENT])
def test_role_is_saved_and_resolved_from_users_column(db, role):
    user = make_user(db, role.value)
    db.commit()
    db.expire(user)

    assert resolve_hr_role(db, user.id) is role
    assert resolve_hr_role_for_user(db, user) is role


def test_role_assignment_updates_users_without_separate_store(db):
    user = make_user(db, HRRole.HR.value)
    updated = assign_hr_role(db, user.id, HRRole.HR_ADMIN)
    db.commit()

    assert updated is user
    assert db.execute(text("SELECT role FROM users WHERE id=:id"), {"id": user.id}).scalar_one() == "HRAdmin"


def test_missing_role_fails_closed(db):
    user = make_user(db)
    with pytest.raises(HRRoleNotAssignedError):
        resolve_hr_role(db, user.id)


@pytest.mark.parametrize("role", ["Bogus", "TechnicalSupport", "candidate"])
def test_non_hr_or_invalid_role_fails_closed_for_hr_permissions(db, role):
    user = make_user(db, None if role in {"Bogus", "candidate"} else role)
    if role in {"Bogus", "candidate"}:
        # These values are deliberately outside the current database CHECK
        # constraint. Bypass it only to simulate legacy/corrupt persisted data
        # and verify that the authorization resolver still fails closed.
        db.execute(text("PRAGMA ignore_check_constraints=ON"))
        db.execute(
            text("UPDATE users SET role=:role WHERE id=:id"),
            {"role": role, "id": user.id},
        )
        db.execute(text("PRAGMA ignore_check_constraints=OFF"))
        db.expire(user)
    with pytest.raises(HRRoleInvalidError):
        resolve_hr_role(db, user.id)


def test_empty_role_fails_closed_even_if_database_check_is_bypassed(db):
    user = make_user(db)
    db.execute(text("PRAGMA ignore_check_constraints=ON"))
    db.execute(text("UPDATE users SET role='' WHERE id=:id"), {"id": user.id})
    db.execute(text("PRAGMA ignore_check_constraints=OFF"))
    db.expire(user)
    with pytest.raises(HRRoleNotAssignedError):
        resolve_hr_role(db, user.id)


def test_hr_management_cannot_be_assigned_through_application(db):
    user = make_user(db, HRRole.HR.value)
    with pytest.raises(HRManagementAssignmentError):
        assign_hr_role(db, user.id, HRRole.HR_MANAGEMENT)


def test_database_rejects_role_outside_declared_system_values(db):
    user = make_user(db, HRRole.HR.value)
    with pytest.raises(IntegrityError):
        db.execute(text("UPDATE users SET role='Bogus' WHERE id=:id"), {"id": user.id})
        db.flush()
"