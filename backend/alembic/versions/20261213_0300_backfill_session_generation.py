"""Backfill ownership generations for pre-existing active sessions."""
from alembic import op
import sqlalchemy as sa

revision = "20261213_0300"
down_revision = "20261213_0200"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.execute(sa.text(
        "UPDATE assessment_attempts SET session_generation = 1 "
        "WHERE active_session_id_hash IS NOT NULL AND session_generation < 1"
    ))
    op.alter_column("assessment_attempts", "session_generation", server_default="1")

def downgrade() -> None:
    op.alter_column("assessment_attempts", "session_generation", server_default="0")
