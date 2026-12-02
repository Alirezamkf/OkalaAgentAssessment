"""Add the successful identity-verification timestamp (Issue #96).

Revision ID: 20261202_0000
Revises: 20261201_0000
Create Date: 2026-12-02 00:00:00

The approved PRD makes identity verification a precondition for the candidate
flow: FR-11 and FR-12 (page 7) require the candidate to prove identity before
anything is shown, FR-15 (page 7) places consent after identity, section 5.2
(page 4) fixes that order, and FR-16 (page 8) makes the start button inactive
until identity holds. Section 11.3 item 4 (page 13) adds that rejecting consent
creates no recording. A later request therefore needs to know, from the database
rather than from the browser, that this invitation already passed identity
verification. Issue #96 records exactly that fact.

Scope
-----
One nullable, timezone-aware column on ``exam_invitations``. Nothing else is
touched: no existing column, constraint, index, or row is modified, and no data
backfill is possible or wanted, because a verification that was never recorded
cannot be inferred after the fact. Every existing invitation correctly starts
unverified (``NULL``).

The column is deliberately separate from ``identity_locked_until`` and
``failed_identity_attempts`` (Issue #89). Those describe the current lockout
state; this one is a historical record of the first successful verification, so a
later lockout caused by failed attempts does not erase it.

Downgrade drops the column, which discards the recorded timestamps. That is the
honest inverse of the upgrade: the state has nowhere to live once the column is
gone. No other table or column is affected.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261202_0000"
down_revision = "20261201_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "exam_invitations",
        sa.Column("identity_verified_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("exam_invitations", "identity_verified_at")
