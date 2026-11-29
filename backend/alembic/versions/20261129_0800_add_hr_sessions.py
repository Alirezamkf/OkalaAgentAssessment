"""Add persistent opaque HR login sessions (Issue #82).

Revision ID: 20261129_0800
Revises: 20261128_0700
Create Date: 2026-11-29 08:00:00

Sessions store only the SHA-256 digest of an opaque bearer token. This table is
independent of the seven-column hr_users table and of candidate invitation
tokens. No existing data is altered.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261129_0800"
down_revision = "20261128_0700"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "hr_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("hr_user_id", sa.BigInteger(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["hr_user_id"],
            ["hr_users.id"],
            name="fk_hr_sessions_hr_user_id_hr_users",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "token_digest", name="uq_hr_sessions_token_digest"
        ),
    )
    op.create_index(
        "ix_hr_sessions_hr_user_id", "hr_sessions", ["hr_user_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_hr_sessions_hr_user_id", table_name="hr_sessions")
    op.drop_table("hr_sessions")
