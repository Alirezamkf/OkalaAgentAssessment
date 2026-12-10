"""Add the active session capability digest to assessment attempts.

Issue #144 makes the existing ``assessment_attempts`` row the single durable
owner of the active browser session. The column stores only the SHA-256 hex
digest of a server-generated session capability; the raw capability is returned
once to the browser that started or re-entered the attempt and is never
persisted.

The column is nullable with no server default, so every existing attempt keeps
its current state (``NULL`` = no browser holds ownership) and no row is
rewritten by this migration. No table, index, constraint, enum, or data change
is introduced.

Revision ID: 20261210_0000
Revises: 20261208_0000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261210_0000"
down_revision = "20261208_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "assessment_attempts",
        sa.Column("active_session_id_hash", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("assessment_attempts", "active_session_id_hash")
