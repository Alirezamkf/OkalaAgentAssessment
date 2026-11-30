"""Add Technical Team accounts and sessions (Issue #250).

Revision ID: 20261129_0900
Revises: 20261129_0800
Create Date: 2026-11-29 09:00:00

Technical Team accounts are separate from HR accounts: this migration creates
their own tables and does not alter hr_users, hr_user_roles, or hr_sessions.
No accounts or credentials are inserted here; initial accounts are created by
the documented administrative provisioning procedure.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261129_0900"
down_revision = "20261129_0800"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "technical_users",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("username", sa.String(length=100), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("display_name", sa.String(length=255), nullable=False),
        sa.Column("profile_image_reference", sa.String(length=500), nullable=True),
        sa.UniqueConstraint("username", name="uq_technical_users_username"),
    )
    op.create_table(
        "technical_sessions",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("token_digest", sa.String(length=64), nullable=False),
        sa.Column("technical_user_id", sa.BigInteger(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["technical_user_id"],
            ["technical_users.id"],
            name="fk_technical_sessions_technical_user_id_technical_users",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "token_digest", name="uq_technical_sessions_token_digest"
        ),
    )
    op.create_index(
        "ix_technical_sessions_technical_user_id",
        "technical_sessions",
        ["technical_user_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_technical_sessions_technical_user_id", table_name="technical_sessions"
    )
    op.drop_table("technical_sessions")
    op.drop_table("technical_users")
