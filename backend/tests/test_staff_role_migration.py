"""Verify the forward migration limits users.role without rewriting users."""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "20261207_0000_limit_staff_user_roles.py"
)


@pytest.fixture
def migration_db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY, "
            "username VARCHAR(100) NOT NULL UNIQUE, "
            "role VARCHAR(32), "
            "CONSTRAINT ck_users_role_allowed CHECK "
            "(role IS NULL OR role IN "
            "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
        )
        connection.exec_driver_sql(
            "INSERT INTO users (id, username, role) VALUES "
            "(1, 'admin', 'HRAdmin'), "
            "(2, 'technical', 'TechnicalSupport'), "
            "(3, 'unassigned', NULL)"
        )
    yield engine
    engine.dispose()


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "staff_role_migration", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_upgrade(engine, action):
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            action()


def test_upgrade_preserves_users_and_limits_role_constraint(migration_db):
    _run_upgrade(migration_db, _migration_module().upgrade)

    with migration_db.connect() as connection:
        users = connection.execute(
            text("SELECT id, username, role FROM users ORDER BY id")
        ).all()
    assert users == [
        (1, "admin", "HRAdmin"),
        (2, "technical", "TechnicalSupport"),
        (3, "unassigned", None),
    ]

    inspector = inspect(migration_db)
    role_column = next(
        column for column in inspector.get_columns("users") if column["name"] == "role"
    )
    assert role_column["nullable"] is True
    checks = inspector.get_check_constraints("users")
    assert len(checks) == 1
    assert "candidate" not in checks[0]["sqltext"]
    assert all(
        role in checks[0]["sqltext"]
        for role in ("HR", "HRAdmin", "HRManagement", "TechnicalSupport")
    )

    with pytest.raises(IntegrityError):
        with migration_db.begin() as connection:
            connection.execute(
                text("INSERT INTO users (id, username, role) VALUES (4, 'candidate', 'candidate')")
            )


def test_upgrade_with_legacy_candidate_role_fails_without_losing_the_user(
    migration_db,
):
    with migration_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, username, role) "
                "VALUES (4, 'legacy-candidate', 'candidate')"
            )
        )

    with pytest.raises(IntegrityError):
        _run_upgrade(migration_db, _migration_module().upgrade)

    with migration_db.connect() as connection:
        legacy_user = connection.execute(
            text("SELECT username, role FROM users WHERE id = 4")
        ).one()
    assert legacy_user == ("legacy-candidate", "candidate")
