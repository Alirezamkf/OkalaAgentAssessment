"""Verify Technical Support shares users and user_sessions metadata."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.database.base import Base
from app.models.hr_user import HRUser
from app.models.user_session import UserSession

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_migration_chain_skips_removed_technical_account_revision():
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
        "20261208_0000",
        "20261210_0000",
    } <= {rev.revision for rev in revisions}
    assert not list(
        (BACKEND_ROOT / "alembic" / "versions").glob("*technical_users*")
    )
    assert not list(
        (BACKEND_ROOT / "alembic" / "versions").glob("*staff_username_reservations*")
    )
    assert all(
        revision.down_revision != "20261130_1000"
        for revision in revisions
    )


def test_unified_models_include_role_fields_and_shared_session_foreign_key():
    users = HRUser.__table__
    sessions = UserSession.__table__
    assert users.name == "users"
    assert users.c.username.unique is True
    assert users.c.role.nullable is True
    assert users.c.display_name.type.length == 255
    assert users.c.display_name.nullable is True
    assert sessions.name == "user_sessions"
    fk = next(iter(sessions.c.user_id.foreign_keys))
    assert fk.target_fullname == "users.id"
    assert "technical_users" not in Base.metadata.tables
    assert "technical_sessions" not in Base.metadata.tables
    assert "staff_username_reservations" not in Base.metadata.tables
