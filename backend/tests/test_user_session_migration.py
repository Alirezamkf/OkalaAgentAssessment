"""Verify the HR session migration on an isolated SQLite database (Issue #82)."""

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
    BACKEND_ROOT / "alembic" / "versions" / "20261129_0800_add_user_sessions.py"
)


@pytest.fixture
def migration_db(tmp_path):
    url = f"sqlite:///{tmp_path / 'migration.db'}"
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "profile_image_reference VARCHAR(500), role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
        )
        connection.exec_driver_sql(
            "INSERT INTO users "
            "(username, password_hash, first_name, last_name, position) "
            "VALUES ('existing', 'hash', 'Existing', 'User', 'Staff')"
        )
    yield engine
    engine.dispose()


def _migration_module():
    spec = importlib.util.spec_from_file_location("user_session_migration", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_with_operations(engine, action):
    with engine.connect() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            action()


def test_migration_chain_has_one_head_after_system_account_revision():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    heads = scripts.get_heads()
    revisions = list(scripts.walk_revisions())
    version_files = list((BACKEND_ROOT / "alembic" / "versions").glob("*.py"))

    assert len(heads) == 1
    assert heads == [scripts.get_current_head()]
    assert all(not rev.is_branch_point and not rev.is_merge_point for rev in revisions)
    assert len(revisions) == len(version_files)
    assert {
        "20261129_0800",
        "20261208_0000",
        "20261210_0000",
    } <= {rev.revision for rev in revisions}
    revision = scripts.get_revision("20261129_0800")
    assert revision.down_revision == "20261120_0710"


def test_upgrade_creates_session_table_and_preserves_users(migration_db):
    module = _migration_module()
    _run_with_operations(migration_db, module.upgrade)

    inspector = inspect(migration_db)
    assert [c["name"] for c in inspector.get_columns("users")] == [
        "id",
        "username",
        "password_hash",
        "first_name",
        "last_name",
        "position",
        "profile_image_reference",
        "role",
    ]
    assert [c["name"] for c in inspector.get_columns("user_sessions")] == [
        "id",
        "token_digest",
        "user_id",
        "issued_at",
        "expires_at",
        "revoked_at",
    ]
    primary_key = inspector.get_pk_constraint("user_sessions")
    assert primary_key["constrained_columns"] == ["id"]

    foreign_keys = inspector.get_foreign_keys("user_sessions")
    assert len(foreign_keys) == 1
    assert foreign_keys[0]["referred_table"] == "users"
    assert foreign_keys[0]["options"].get("ondelete") == "CASCADE"

    uniques = inspector.get_unique_constraints("user_sessions")
    assert any(u["column_names"] == ["token_digest"] for u in uniques)
    indexes = inspector.get_indexes("user_sessions")
    assert any(
        index["name"] == "ix_user_sessions_user_id"
        and index["column_names"] == ["user_id"]
        for index in indexes
    )

    with migration_db.connect() as connection:
        assert connection.execute(
            text("SELECT COUNT(*) FROM user_sessions")
        ).scalar_one() == 0
        assert connection.execute(
            text("SELECT username FROM users")
        ).scalar_one() == "existing"


def test_downgrade_removes_only_session_table(migration_db):
    module = _migration_module()
    _run_with_operations(
        migration_db,
        lambda: (module.upgrade(), module.downgrade()),
    )

    inspector = inspect(migration_db)
    assert "user_sessions" not in inspector.get_table_names()
    assert "users" in inspector.get_table_names()
    with migration_db.connect() as connection:
        assert connection.execute(
            text("SELECT username FROM users")
        ).scalar_one() == "existing"
