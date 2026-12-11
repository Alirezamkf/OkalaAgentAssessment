"""Add the active session capability digest to assessment attempts.

Issue #144 makes the existing ``assessment_attempts`` row the single durable
owner of the active browser session. The browser generates the session
capability itself and keeps the raw value in its own storage; the Backend stores
only that capability's SHA-256 hex digest. The raw capability is never
persisted, and it is never returned in a Backend response.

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
