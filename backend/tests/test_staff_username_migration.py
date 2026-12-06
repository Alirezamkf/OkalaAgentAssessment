"""Migration tests for global staff username reservations (Issue #245)."""

import os
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
POSTGRES_URL = os.getenv("ISSUE245_TEST_POSTGRES_URL")


def test_migration_chain_has_one_head():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["20261203_0000"]
    revision = scripts.get_revision("20261130_1000")
    assert revision.down_revision == "20261129_0900"


@pytest.fixture
def migration_db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE users ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, username VARCHAR(100) NOT NULL UNIQUE, "
            "password_hash VARCHAR(255) NOT NULL, first_name VARCHAR(100) NOT NULL, "
            "last_name VARCHAR(100) NOT NULL, position VARCHAR(150) NOT NULL, "
            "profile_image_reference VARCHAR(500), role VARCHAR(32) CHECK (role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')))"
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


def _run_upgrade(engine):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    module = _load_module()
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            module.upgrade()


def _run_downgrade(engine):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            _load_module().downgrade()


def _seed(engine, hr_usernames=(), technical_usernames=()):
    with engine.begin() as connection:
        for username in hr_usernames:
            connection.execute(
                text(
                    "INSERT INTO users "
                    "(username, password_hash, first_name, last_name, position) "
                    "VALUES (:u, 'h', 'H', 'R', 'Recruiter')"
                ),
                {"u": username},
            )
        for username in technical_usernames:
            connection.execute(
                text(
                    "INSERT INTO technical_users "
                    "(username, password_hash, display_name) "
                    "VALUES (:u, 'h', 'Tech')"
                ),
                {"u": username},
            )


def _reservations(engine):
    with engine.connect() as connection:
        return connection.execute(
            text(
                "SELECT username, normalized_username, owner, hr_user_id, "
                "technical_user_id FROM staff_username_reservations ORDER BY id"
            )
        ).all()


def test_upgrade_backfills_both_stores_and_enforces_uniqueness(migration_db):
    _seed(migration_db, ["HR.One"], ["tech.one"])
    _run_upgrade(migration_db)

    assert _reservations(migration_db) == [
        ("HR.One", "hr.one", "HR", 1, None),
        ("tech.one", "tech.one", "TECHNICAL_SUPPORT", None, 1),
    ]
    with migration_db.connect() as connection:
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

    _run_downgrade(migration_db)
    assert "staff_username_reservations" not in inspect(migration_db).get_table_names()


def test_upgrade_uses_python_casefold_for_unicode(migration_db):
    # 'ß'.casefold() == 'ss', while 'ß'.lower() == 'ß'. A lower(trim()) preflight
    # would miss this cross-store collision.
    assert "Straße".casefold() == "strasse"
    assert "Straße".lower() != "strasse"
    _seed(migration_db, ["Straße"], ["  STRASSE  "])

    with pytest.raises(RuntimeError, match="strasse") as excinfo:
        _run_upgrade(migration_db)
    message = str(excinfo.value)
    assert "HR account id(s) 1" in message
    assert "TECHNICAL_SUPPORT account id(s) 1" in message
    assert "password" not in message.lower()
    assert "token" not in message.lower()
    assert "staff_username_reservations" not in inspect(migration_db).get_table_names()


def test_upgrade_backfills_unicode_casefold_without_collision(migration_db):
    _seed(migration_db, ["Straße"], ["tech.one"])
    _run_upgrade(migration_db)
    assert _reservations(migration_db) == [
        ("Straße", "strasse", "HR", 1, None),
        ("tech.one", "tech.one", "TECHNICAL_SUPPORT", None, 1),
    ]


def test_upgrade_fails_on_cross_store_collision_without_partial_rows(migration_db):
    _seed(migration_db, ["shared"], ["SHARED"])
    with pytest.raises(RuntimeError, match="across stores"):
        _run_upgrade(migration_db)
    assert "staff_username_reservations" not in inspect(migration_db).get_table_names()


@pytest.mark.parametrize(
    "hr_usernames, technical_usernames, owner",
    [
        (["dup", " DUP "], [], "HR"),
        ([], ["dup", "DUP"], "TECHNICAL_SUPPORT"),
    ],
)
def test_upgrade_fails_on_intra_store_duplicates(
    migration_db, hr_usernames, technical_usernames, owner
):
    _seed(migration_db, hr_usernames, technical_usernames)
    with pytest.raises(RuntimeError, match=f"multiple {owner}") as excinfo:
        _run_upgrade(migration_db)
    assert "account id(s) 1, 2" in str(excinfo.value)
    assert "staff_username_reservations" not in inspect(migration_db).get_table_names()


def test_upgrade_handles_empty_stores(migration_db):
    _run_upgrade(migration_db)
    assert _reservations(migration_db) == []


@pytest.mark.skipif(not POSTGRES_URL, reason="disposable PostgreSQL URL not provided")
def test_postgres_sequence_advances_after_populated_backfill():
    """A normal ORM insert after backfill must not collide with a seeded id."""

    from sqlalchemy.orm import Session

    from app.services.staff_username import reserve_staff_username

    engine = create_engine(POSTGRES_URL)
    with engine.begin() as connection:
        if "staff_username_reservations" in inspect(connection).get_table_names():
            connection.execute(text("DROP TABLE staff_username_reservations"))
        # Delete dependants before their parents so foreign keys stay satisfied.
        for table in (
            "technical_sessions",
            "technical_users",
            "user_sessions",
            "users",
        ):
            connection.execute(text(f"DELETE FROM {table}"))
        connection.execute(
            text(
                "INSERT INTO users "
                "(username, password_hash, first_name, last_name, position) "
                "VALUES ('seq.hr', 'h', 'H', 'R', 'Recruiter'), "
                "('seq.hr2', 'h', 'H', 'R', 'Recruiter')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO technical_users "
                "(username, password_hash, display_name) "
                "VALUES ('seq.tech', 'h', 'Tech')"
            )
        )

    _run_upgrade(engine)
    seeded = _reservations(engine)
    assert len(seeded) == 3
    seeded_ids = set()
    with engine.connect() as connection:
        seeded_ids = set(
            connection.execute(
                text("SELECT id FROM staff_username_reservations")
            ).scalars()
        )

    session = Session(engine)
    try:
        user = session.scalar(
            text("SELECT id FROM users WHERE username = 'seq.hr'")
        )
        new_reservation = reserve_staff_username(
            session,
            username="seq.new",
            owner="HR",
            hr_user_id=int(user),
        )
        session.commit()
        session.refresh(new_reservation)
        generated_id = new_reservation.id
    finally:
        session.close()

    assert generated_id not in seeded_ids
    assert generated_id > max(seeded_ids)
    engine.dispose()
