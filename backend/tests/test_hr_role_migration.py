"""Role column is part of the baseline schema; no role-table revision exists."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_role_storage_is_in_baseline_and_revision_chain_is_linear():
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
        "20261207_0000",
        "20261129_0800",
        "20261210_0000",
    } <= {rev.revision for rev in revisions}
    assert scripts.get_revision("20261208_0000").down_revision == "20261207_0000"
    assert scripts.get_revision("20261129_0800").down_revision == "20261120_0710"
    assert not list((BACKEND_ROOT / "alembic" / "versions").glob("*hr_user_roles*"))

    baseline = (BACKEND_ROOT / "alembic" / "versions" / "20261120_0710_replace_question_bank_with_templates.py").read_text(encoding="utf-8")
    assert 'sa.Column("role", sa.String(length=32), nullable=True)' in baseline
    assert "ck_users_role_allowed" in baseline
    assert "TechnicalSupport" in baseline and "candidate" in baseline

    model = (BACKEND_ROOT / "app" / "models" / "hr_user.py").read_text(encoding="utf-8")
    migration = (BACKEND_ROOT / "alembic" / "versions" / "20261207_0000_limit_staff_user_roles.py").read_text(encoding="utf-8")
    assert "role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport')" in model
    assert "_NEW_ROLE_CHECK" in migration
    assert 'down_revision = "20261203_0000"' in migration
