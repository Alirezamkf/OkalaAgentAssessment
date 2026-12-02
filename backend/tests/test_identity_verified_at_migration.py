"""Migration tests for the identity-verification timestamp (Issue #96).

Two layers:

* The revision chain is checked without a database, so a broken ``down_revision``
  or a second head fails fast.
* The upgrade and downgrade are executed against real PostgreSQL, because the
  requirement is a timezone-aware column and SQLite cannot prove that. The
  PostgreSQL tests skip when no disposable URL is provided, matching the other
  migration suites in this repository.

The migration module is loaded directly and run through an Alembic
``Operations`` context, so the tests exercise the migration's own
``upgrade()``/``downgrade()`` rather than a hand-written copy of its DDL.
"""

import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]
POSTGRES_URL = os.getenv("ISSUE96_TEST_POSTGRES_URL")
REVISION = "20261202_0000"
PARENT_REVISION = "20261201_0000"
MIGRATION_FILE = "20261202_0000_add_identity_verified_at.py"


def _load_module():
    path = BACKEND_ROOT / "alembic" / "versions" / MIGRATION_FILE
    spec = importlib.util.spec_from_file_location("issue96_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, direction: str) -> None:
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    module = _load_module()
    with engine.begin() as connection:
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            getattr(module, direction)()


def _columns(engine, table: str) -> dict:
    with engine.connect() as connection:
        return {
            column["name"]: column
            for column in inspect(connection).get_columns(table)
        }


# ---------------------------------------------------------------------------
# Revision chain
# ---------------------------------------------------------------------------


def test_revision_chain_has_one_head_and_this_revision_is_in_it():
    """This revision must sit on the single chain, not necessarily at its tip.

    A later migration (Issue #97 adds ``20261202_0100``) legitimately becomes the
    head, so the assertion is that the chain still has exactly one head and that
    this revision is reachable from it, rather than that this revision is the tip.
    """

    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    heads = scripts.get_heads()
    assert len(heads) == 1
    assert REVISION in {revision.revision for revision in scripts.walk_revisions()}
    revision = scripts.get_revision(REVISION)
    assert revision.down_revision == PARENT_REVISION


def test_migration_declares_the_expected_identifiers():
    module = _load_module()
    assert module.revision == REVISION
    assert module.down_revision == PARENT_REVISION


def test_no_historical_migration_was_modified():
    """The new column arrives in its own revision, not by editing history."""

    versions = BACKEND_ROOT / "alembic" / "versions"
    for path in versions.glob("*.py"):
        if path.name == MIGRATION_FILE:
            continue
        source = path.read_text(encoding="utf-8")
        assert "identity_verified_at" not in source, path.name


# ---------------------------------------------------------------------------
# PostgreSQL upgrade / downgrade
# ---------------------------------------------------------------------------

pytestmark_postgres = pytest.mark.skipif(
    not POSTGRES_URL, reason="disposable PostgreSQL URL not provided"
)


@pytest.fixture
def pg_engine():
    engine = create_engine(POSTGRES_URL)
    with engine.begin() as connection:
        # Start from a clean invitation table for this test only.
        connection.execute(text("DROP TABLE IF EXISTS exam_invitations CASCADE"))
        connection.execute(
            text(
                "CREATE TABLE exam_invitations ("
                "id BIGSERIAL PRIMARY KEY, "
                "candidate_id BIGINT NOT NULL, "
                "exam_id BIGINT NOT NULL, "
                "token_hash VARCHAR(64) NOT NULL, "
                "status VARCHAR(20) NOT NULL DEFAULT 'Pending', "
                "created_at TIMESTAMPTZ NOT NULL, "
                "expires_at TIMESTAMPTZ NOT NULL, "
                "failed_identity_attempts INTEGER NOT NULL DEFAULT 0, "
                "identity_locked_until TIMESTAMPTZ)"
            )
        )
    yield engine
    engine.dispose()


@pytestmark_postgres
def test_upgrade_adds_a_nullable_timestamptz_column(pg_engine):
    assert "identity_verified_at" not in _columns(pg_engine, "exam_invitations")

    _run(pg_engine, "upgrade")

    column = _columns(pg_engine, "exam_invitations")["identity_verified_at"]
    assert column["nullable"] is True
    assert column["type"].timezone is True
    assert column["type"].python_type is datetime


@pytestmark_postgres
def test_upgrade_leaves_existing_rows_unverified(pg_engine):
    with pg_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, created_at, expires_at) "
                "VALUES (1, 1, 'hash', now(), now() + interval '1 day')"
            )
        )

    _run(pg_engine, "upgrade")

    with pg_engine.connect() as connection:
        value = connection.execute(
            text("SELECT identity_verified_at FROM exam_invitations")
        ).scalar_one()
        assert value is None


@pytestmark_postgres
def test_upgrade_preserves_lockout_state(pg_engine):
    locked_until = datetime.now(timezone.utc) + timedelta(minutes=15)
    with pg_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, created_at, expires_at, "
                "failed_identity_attempts, identity_locked_until) "
                "VALUES (1, 1, 'hash', now(), now() + interval '1 day', 5, :locked)"
            ),
            {"locked": locked_until},
        )

    _run(pg_engine, "upgrade")

    with pg_engine.connect() as connection:
        row = connection.execute(
            text(
                "SELECT failed_identity_attempts, identity_locked_until, "
                "identity_verified_at FROM exam_invitations"
            )
        ).one()
    assert row[0] == 5
    assert row[1] is not None
    assert row[2] is None


@pytestmark_postgres
def test_downgrade_drops_the_column_and_keeps_the_table(pg_engine):
    _run(pg_engine, "upgrade")
    assert "identity_verified_at" in _columns(pg_engine, "exam_invitations")

    _run(pg_engine, "downgrade")

    columns = _columns(pg_engine, "exam_invitations")
    assert "identity_verified_at" not in columns
    # Nothing else is touched: the lockout columns and the table survive.
    assert "failed_identity_attempts" in columns
    assert "identity_locked_until" in columns
    assert "exam_invitations" in inspect(pg_engine).get_table_names()


@pytestmark_postgres
def test_upgrade_downgrade_upgrade_round_trip(pg_engine):
    _run(pg_engine, "upgrade")
    _run(pg_engine, "downgrade")
    _run(pg_engine, "upgrade")

    column = _columns(pg_engine, "exam_invitations")["identity_verified_at"]
    assert column["nullable"] is True
    assert column["type"].timezone is True


@pytestmark_postgres
def test_upgraded_column_stores_a_timezone_aware_value(pg_engine):
    _run(pg_engine, "upgrade")
    stamp = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

    with pg_engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO exam_invitations "
                "(candidate_id, exam_id, token_hash, created_at, expires_at, "
                "identity_verified_at) "
                "VALUES (1, 1, 'hash', now(), now() + interval '1 day', :stamp)"
            ),
            {"stamp": stamp},
        )

    with pg_engine.connect() as connection:
        stored = connection.execute(
            text("SELECT identity_verified_at FROM exam_invitations")
        ).scalar_one()
    assert stored == stamp
    assert stored.tzinfo is not None
