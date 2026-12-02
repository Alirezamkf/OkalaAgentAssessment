"""Verify the Technical Team migration on an isolated SQLite database (#250)."""

import importlib.util
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "20261129_0900_add_technical_users_and_sessions.py"
)


@pytest.fixture
def migration_db(tmp_path):
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    engine = create_engine(url)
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
            "hr_user_id INTEGER PRIMARY KEY, role VARCHAR(20) NOT NULL)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE hr_sessions ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "token_digest VARCHAR(64) NOT NULL UNIQUE, "
            "hr_user_id INTEGER NOT NULL, "
            "issued_at DATETIME NOT NULL, expires_at DATETIME NOT NULL, "
            "revoked_at DATETIME)"
        )
        connection.exec_driver_sql(
            "INSERT INTO hr_users "
            "(username, password_hash, first_name, last_name, position) "
            "VALUES ('existing', 'hash', 'Existing', 'User', 'Staff')"
        )
    yield engine
    engine.dispose()


def _migration_module():
    spec = importlib.util.spec_from_file_location(
        "technical_migration", MIGRATION_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_with_operations(engine, action):
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            action()


def test_migration_chain_has_one_head_after_technical_revision():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["20261202_0100"]
    revision = scripts.get_revision("20261129_0900")
    assert revision.down_revision == "20261129_0800"


def test_upgrade_creates_only_technical_tables(migration_db):
    module = _migration_module()
    _run_with_operations(migration_db, module.upgrade)

    inspector = inspect(migration_db)
    assert [c["name"] for c in inspector.get_columns("technical_users")] == [
        "id",
        "username",
        "password_hash",
        "display_name",
        "profile_image_reference",
    ]
    assert [c["name"] for c in inspector.get_columns("technical_sessions")] == [
        "id",
        "token_digest",
        "technical_user_id",
        "issued_at",
        "expires_at",
        "revoked_at",
    ]

    foreign_keys = inspector.get_foreign_keys("technical_sessions")
    assert len(foreign_keys) == 1
    assert foreign_keys[0]["referred_table"] == "technical_users"
    assert foreign_keys[0]["options"].get("ondelete") == "CASCADE"

    uniques = inspector.get_unique_constraints("technical_users")
    assert any(u["column_names"] == ["username"] for u in uniques)
    uniques = inspector.get_unique_constraints("technical_sessions")
    assert any(u["column_names"] == ["token_digest"] for u in uniques)

    # Existing HR structures are untouched, including the seven-column table.
    assert [c["name"] for c in inspector.get_columns("hr_users")] == [
        "id",
        "username",
        "password_hash",
        "first_name",
        "last_name",
        "position",
        "profile_image_reference",
    ]
    assert "hr_user_roles" in inspector.get_table_names()
    assert "hr_sessions" in inspector.get_table_names()


def test_downgrade_removes_only_technical_tables(migration_db):
    module = _migration_module()
    _run_with_operations(
        migration_db,
        lambda: (module.upgrade(), module.downgrade()),
    )

    inspector = inspect(migration_db)
    assert "technical_users" not in inspector.get_table_names()
    assert "technical_sessions" not in inspector.get_table_names()
    assert "hr_users" in inspector.get_table_names()
    assert "hr_user_roles" in inspector.get_table_names()
    assert "hr_sessions" in inspector.get_table_names()
    with migration_db.connect() as connection:
        assert connection.execute(
            text("SELECT username FROM hr_users")
        ).scalar_one() == "existing"
