"""Keep unowned Attempts at generation zero after the compatibility backfill."""
from alembic import op

revision = "20261213_0400"
down_revision = "20261213_0300"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("assessment_attempts", "session_generation", server_default="0")


def downgrade() -> None:
    op.alter_column("assessment_attempts", "session_generation", server_default="1")
