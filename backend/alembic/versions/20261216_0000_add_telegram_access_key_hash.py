"""Add the single permanent Telegram access-key digest to staff users."""

from alembic import op
import sqlalchemy as sa

revision = "20261216_0000"
down_revision = "20261215_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("telegram_access_key_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "telegram_access_key_hash")
