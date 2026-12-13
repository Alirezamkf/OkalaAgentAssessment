"""Track the displaced browser-session capability for safe takeover."""

from alembic import op
import sqlalchemy as sa

revision = "20261213_0000"
down_revision = "20261210_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assessment_attempts",
        sa.Column("previous_session_id_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("assessment_attempts", "previous_session_id_hash")
