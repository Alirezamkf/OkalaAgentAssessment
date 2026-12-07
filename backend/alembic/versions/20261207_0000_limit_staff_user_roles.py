"""Restrict users.role to the supported staff roles.

Revision ID: 20261207_0000
Revises: 20261203_0000
"""

from alembic import op


revision = "20261207_0000"
down_revision = "20261203_0000"
branch_labels = None
depends_on = None


_NEW_ROLE_CHECK = (
    "role IS NULL OR role IN ('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport')"
)
_PREVIOUS_ROLE_CHECK = (
    "role IS NULL OR role IN "
    "('HR', 'HRAdmin', 'HRManagement', 'TechnicalSupport', 'candidate')"
)


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("ck_users_role_allowed", type_="check")
        batch_op.create_check_constraint("ck_users_role_allowed", _NEW_ROLE_CHECK)


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("ck_users_role_allowed", type_="check")
        batch_op.create_check_constraint(
            "ck_users_role_allowed", _PREVIOUS_ROLE_CHECK
        )
