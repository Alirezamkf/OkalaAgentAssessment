"""Add the TabVisible attempt event value (Issue #18).

Revision ID: 20261201_0000
Revises: 20261130_1000
Create Date: 2026-12-01 00:00:00

The approved PRD lists 11 proctoring event types. Issue #18 adds ``TabVisible``
as an explicit product-owner refinement, bringing the approved contract to 12
values. ``TabVisible`` (document becoming visible again) is distinct from both
``TabHidden`` and ``Reentered`` (re-entry into an assessment session).

On PostgreSQL this migration adds the value to the existing native enum type.
SQLite has no native enum type, so the DDL is dialect-guarded and skipped there;
SQLite's VARCHAR-based mapping does not need a schema change.

Downgrade is intentionally a no-op for the enum value. PostgreSQL provides no
standard safe operation to remove a single enum value, and dropping/recreating
the type would destroy existing rows. The upgrade is idempotent
(``ADD VALUE IF NOT EXISTS``), so upgrading again after a downgrade succeeds
even though the value remains in the database. No table, type, or data is
dropped in either direction.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261201_0000"
down_revision = "20261130_1000"
branch_labels = None
depends_on = None


APPROVED_EVENT_VALUES = (
    "TabHidden",
    "CameraStopped",
    "ScreenShareStopped",
    "CopyAttempt",
    "PasteAttempt",
    "Reentered",
    "ConcurrentSessionBlocked",
    "Idle",
    "NetworkDisconnected",
    "NetworkRestored",
    "RecordingGap",
    "TabVisible",
)


def upgrade() -> None:
    # PostgreSQL 18 supports ALTER TYPE ... ADD VALUE IF NOT EXISTS. The value
    # is added on its own; no statement in this migration writes a row using
    # it, so the enum change is not combined with data writes in one statement.
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE attempt_event_type ADD VALUE IF NOT EXISTS 'TabVisible'")


def downgrade() -> None:
    # Intentionally no-op. PostgreSQL cannot safely remove one enum value.
    # The value remains; a subsequent upgrade is a no-op and still succeeds.
    return
