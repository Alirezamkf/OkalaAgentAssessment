"""Mark and protect the initial HRManagement system account.

Revision ID: 20261208_0000
Revises: 20261207_0000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261208_0000"
down_revision = "20261207_0000"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_system_account",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    with op.batch_alter_table("users") as batch_op:
        batch_op.create_check_constraint(
            "ck_users_system_account_role",
            "NOT is_system_account OR "
            "(role IS NOT NULL AND role = 'HRManagement')",
        )
    op.create_index(
        "uq_users_single_system_account",
        "users",
        ["is_system_account"],
        unique=True,
        postgresql_where=sa.text("is_system_account"),
        sqlite_where=sa.text("is_system_account = 1"),
    )

    dialect = op.get_bind().dialect.name
    if dialect == "postgresql":
        op.execute(
            """
            CREATE FUNCTION protect_system_hr_account() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN
                    IF OLD.is_system_account THEN
                        RAISE EXCEPTION 'System HRManagement account is protected';
                    END IF;
                    RETURN OLD;
                END IF;

                IF OLD.is_system_account AND (
                    NEW.role IS DISTINCT FROM OLD.role
                    OR NEW.is_system_account IS DISTINCT FROM TRUE
                ) THEN
                    RAISE EXCEPTION 'System HRManagement account is protected';
                END IF;
                RETURN NEW;
            END;
            $$ LANGUAGE plpgsql
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_protect_system_hr_account_delete
            BEFORE DELETE ON users
            FOR EACH ROW EXECUTE FUNCTION protect_system_hr_account()
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_protect_system_hr_account_update
            BEFORE UPDATE OF role, is_system_account ON users
            FOR EACH ROW EXECUTE FUNCTION protect_system_hr_account()
            """
        )
    elif dialect == "sqlite":
        op.execute(
            """
            CREATE TRIGGER trg_protect_system_hr_account_delete
            BEFORE DELETE ON users
            WHEN OLD.is_system_account = 1
            BEGIN
                SELECT RAISE(ABORT, 'System HRManagement account is protected');
            END
            """
        )
        op.execute(
            """
            CREATE TRIGGER trg_protect_system_hr_account_update
            BEFORE UPDATE OF role, is_system_account ON users
            WHEN OLD.is_system_account = 1 AND (
                NEW.role IS NOT OLD.role OR NEW.is_system_account IS NOT 1
            )
            BEGIN
                SELECT RAISE(ABORT, 'System HRManagement account is protected');
            END
            """
        )
    else:
        raise RuntimeError(
            f"System-account protections are not implemented for {dialect}"
        )


def downgrade() -> None:
    bind = op.get_bind()
    existing_system_account = bind.scalar(
        sa.text(
            "SELECT id FROM users WHERE is_system_account = TRUE LIMIT 1"
        )
    )
    if existing_system_account is not None:
        raise RuntimeError(
            "Cannot remove system-account protections while a system account exists"
        )

    dialect = bind.dialect.name
    if dialect == "postgresql":
        op.execute("DROP TRIGGER trg_protect_system_hr_account_delete ON users")
        op.execute("DROP TRIGGER trg_protect_system_hr_account_update ON users")
        op.execute("DROP FUNCTION protect_system_hr_account()")
    elif dialect == "sqlite":
        op.execute("DROP TRIGGER trg_protect_system_hr_account_delete")
        op.execute("DROP TRIGGER trg_protect_system_hr_account_update")
    else:
        raise RuntimeError(
            f"System-account protections are not implemented for {dialect}"
        )

    op.drop_index("uq_users_single_system_account", table_name="users")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("ck_users_system_account_role", type_="check")
    op.drop_column("users", "is_system_account")
