"""Migration tests for global staff username reservations (Issue #245)."""

from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_migration_chain_has_one_head():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261130_1000"]
    revision = scripts.get_revision("20261130_1000")
    assert revision.down_revision == "20261129_0900"


@pytest.fixture
def migration_db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE hr_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "profile_image_reference VARCHAR(500))"
        )
        connection.exec_driver_sql(
            "CREATE TABLE technical_users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, "
            "display_name VARCHAR(255) NOT NULL, profile_image_reference VARCHAR(500))"
        )
    return engine


def _load_module():
    import importlib.util

    path = (
        BACKEND_ROOT
        / "alembic"
        / "versions"
        / "20261130_1000_add_staff_username_reservations.py"
    )
    spec = importlib.util.spec_from_file_location("issue245_reservation_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_upgrade_backfills_both_stores_and_enforces_uniqueness(migration_db):
    with migration_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO hr_users "
                "(username, password_hash, first_name, last_name, position) "
                "VALUES ('HR.One', 'h', 'H', 'R', 'Recruiter')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO technical_users "
                "(username, password_hash, display_name) "
                "VALUES ('tech.one', 'h', 'Tech')"
            )
        )

    module = _load_module()
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with migration_db.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            module.upgrade()

    with migration_db.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT username, normalized_username, owner, hr_user_id, "
                "technical_user_id FROM staff_username_reservations "
                "ORDER BY owner"
            )
        ).all()
        assert rows == [
            ("HR.One", "hr.one", "HR", 1, None),
            ("tech.one", "tech.one", "TECHNICAL_SUPPORT", None, 1),
        ]
        constraints = inspect(connection).get_unique_constraints(
            "staff_username_reservations"
        )
        assert any(
            constraint["name"] == "uq_staff_username_reservations_normalized"
            and "normalized_username" in constraint["column_names"]
            for constraint in constraints
        )
        with pytest.raises(Exception):
            connection.execute(
                text(
                    "INSERT INTO staff_username_reservations "
                    "(username, normalized_username, owner) "
                    "VALUES ('dup', 'hr.one', 'HR')"
                )
            )
        connection.rollback()

    with migration_db.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            module.downgrade()
    assert "staff_username_reservations" not in inspect(migration_db).get_table_names()


def test_upgrade_fails_on_existing_cross_store_collision(migration_db):
    with migration_db.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO hr_users "
                "(username, password_hash, first_name, last_name, position) "
                "VALUES ('shared', 'h', 'H', 'R', 'Recruiter')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO technical_users "
                "(username, password_hash, display_name) "
                "VALUES ('SHARED', 'h', 'Tech')"
            )
        )

    module = _load_module()
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with pytest.raises(RuntimeError, match="already share"):
        with migration_db.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                module.upgrade()
