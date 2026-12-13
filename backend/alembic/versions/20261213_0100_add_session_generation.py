"""Add monotonic candidate session ownership generation."""

from alembic import op
import sqlalchemy as sa

revision = "20261213_0100"
down_revision = "20261213_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assessment_attempts",
        sa.Column("session_generation", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("assessment_attempts", "session_generation")
