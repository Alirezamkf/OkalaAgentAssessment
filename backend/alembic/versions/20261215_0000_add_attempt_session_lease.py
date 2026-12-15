"""Add an expiring lease to candidate browser session ownership."""

from alembic import op
import sqlalchemy as sa

revision = "20261215_0000"
down_revision = "20261213_0400"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assessment_attempts",
        sa.Column("session_lease_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text(
            "UPDATE assessment_attempts SET session_lease_expires_at = "
            "CURRENT_TIMESTAMP + INTERVAL '45 seconds' "
            "WHERE active_session_id_hash IS NOT NULL"
        ))
    elif bind.dialect.name == "sqlite":
        op.execute(sa.text(
            "UPDATE assessment_attempts SET session_lease_expires_at = "
            "datetime('now', '+45 seconds') WHERE active_session_id_hash IS NOT NULL"
        ))


def downgrade() -> None:
    op.drop_column("assessment_attempts", "session_lease_expires_at")
