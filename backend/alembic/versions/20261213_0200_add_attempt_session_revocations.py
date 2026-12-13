"""Persist all displaced candidate session hashes."""
from alembic import op
import sqlalchemy as sa

revision = "20261213_0200"
down_revision = "20261213_0100"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.create_table(
        "attempt_session_revocations",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("attempt_id", sa.BigInteger(), sa.ForeignKey("assessment_attempts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id_hash", sa.String(length=64), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.UniqueConstraint("attempt_id", "session_id_hash", name="uq_attempt_session_revocation"),
    )
    op.create_index("ix_attempt_session_revocations_attempt_id", "attempt_session_revocations", ["attempt_id"])

def downgrade() -> None:
    op.drop_index("ix_attempt_session_revocations_attempt_id", table_name="attempt_session_revocations")
    op.drop_table("attempt_session_revocations")
