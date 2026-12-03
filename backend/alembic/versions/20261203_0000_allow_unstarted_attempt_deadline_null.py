"""Allow an unstarted assessment attempt to have no deadline (Issue #110).

Revision ID: 20261203_0000
Revises: 20261202_0100

The PRD startup order requires identity verification and consent before device
checks, and requires the assessment to start only after the required recording
sources are ready. Issue #110 prepares the attempt in Not Started; Issue #120
performs the final transition to In Progress and sets the authoritative start
time and deadline together.

A Not Started attempt therefore needs started_at=NULL and deadline_at=NULL.
This migration changes only the nullability of deadline_at. Existing deadline
values are preserved exactly; no existing timestamps or rows are rewritten.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261203_0000"
down_revision = "20261202_0100"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "assessment_attempts",
        "deadline_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=True,
    )


def downgrade() -> None:
    # Restores the original NOT NULL contract. This fails loudly if any
    # prepared attempt still has a NULL deadline, which is the correct
    # behaviour: silently inventing a deadline for an unstarted attempt would
    # fabricate a server clock value that never existed. Start or remove those
    # attempts before downgrading.
    op.alter_column(
        "assessment_attempts",
        "deadline_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
    )
