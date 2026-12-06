"""Migration coverage for staff username reservations after account unification."""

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
    BACKEND_ROOT / "alembic" / "versions" / "20261130_1000_add_staff_username_reservations.py"
)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "username VARCHAR(100) NOT NULL UNIQUE, password_hash VARCHAR(255) NOT NULL, "
            "first_name VARCHAR(100) NOT NULL, last_name VARCHAR(100) NOT NULL, "
            "position VARCHAR(150) NOT NULL, display_name VARCHAR(255), "
            "profile_image_reference VARCHAR(500), role VARCHAR(32))"
        )
    yield engine
    engine.dispose()


def _migration():
    spec = importlib.util.spec_from_file_location("staff_reservation_migration", MIGRATION_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, action):
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            action()


def _seed(engine, username: str, role: str):
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (username, password_hash, first_name, last_name, "
                "position, display_name, role) VALUES (:username, 'hash', 'Given', '', "
                "'Technical Support', 'Support', :role)"
            ),
            {"username": username, "role": role},
        )


def test_chain_skips_removed_technical_account_revision():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261203_0000"]
    assert scripts.get_revision("20261130_1000").down_revision == "20261129_0800"


def test_migration_backfills_both_staff_roles_from_users(db):
    _seed(db, "hr.user", "HR")
    _seed(db, "tech.user", "TechnicalSupport")
    migration = _migration()
    _run(db, migration.upgrade)

    with db.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT username, owner, hr_user_id, technical_user_id "
                "FROM staff_username_reservations ORDER BY id"
            )
        ).all()
    assert rows == [
        ("hr.user", "HR", 1, None),
        ("tech.user", "TECHNICAL_SUPPORT", None, 2),
    ]
    assert "technical_users" not in inspect(db).get_table_names()
    assert "technical_sessions" not in inspect(db).get_table_names()


def test_migration_fails_closed_for_casefold_collisions_in_shared_users(db):
    _seed(db, "Straße", "HR")
    _seed(db, "STRASSE", "TechnicalSupport")
    with pytest.raises(RuntimeError, match="strasse"):
        _run(db, _migration().upgrade)
    assert "staff_username_reservations" not in inspect(db).get_table_names()
