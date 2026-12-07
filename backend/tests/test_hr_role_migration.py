"""Role column is part of the baseline schema; no role-table revision exists."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_role_storage_is_in_baseline_and_revision_chain_is_linear():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["20261203_0000"]
    assert scripts.get_revision("20261129_0800").down_revision == "20261120_0710"
    assert not list((BACKEND_ROOT / "alembic" / "versions").glob("*hr_user_roles*"))

    baseline = (BACKEND_ROOT / "alembic" / "versions" / "20261120_0710_replace_question_bank_with_templates.py").read_text(encoding="utf-8")
    assert 'sa.Column("role", sa.String(length=32), nullable=True)' in baseline
    assert "ck_users_role_allowed" in baseline
    assert "TechnicalSupport" in baseline and "candidate" in baseline
