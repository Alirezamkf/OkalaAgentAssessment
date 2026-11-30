"""Add global staff username reservations (Issue #245).

Revision ID: 20261130_1000
Revises: 20261129_0900
Create Date: 2026-11-30 10:00:00

Creates one shared username registry for HR and Technical Support. The unique
constraint on the normalized username makes cross-role uniqueness a database
invariant, so concurrent provisioning cannot create two accounts with the same
username. Existing accounts are backfilled first; a cross-table collision makes
the migration fail safely rather than choosing an owner.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261130_1000"
down_revision = "20261129_0900"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "staff_username_reservations",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("username", sa.String(length=100), nullable=False),
        sa.Column("normalized_username", sa.String(length=100), nullable=False),
        sa.Column("owner", sa.String(length=20), nullable=False),
        sa.Column("hr_user_id", sa.BigInteger(), nullable=True),
        sa.Column("technical_user_id", sa.BigInteger(), nullable=True),
        sa.CheckConstraint(
            "owner IN ('HR', 'TECHNICAL_SUPPORT')",
            name="ck_staff_username_reservations_owner",
        ),
        sa.UniqueConstraint(
            "normalized_username", name="uq_staff_username_reservations_normalized"
        ),
    )

    # Detect pre-existing cross-store collisions before backfilling. The
    # migration must never silently decide which account owns a username.
    connection = op.get_bind()
    collisions = connection.execute(
        sa.text(
            "SELECT lower(trim(h.username)) AS normalized "
            "FROM hr_users h JOIN technical_users t "
            "ON lower(trim(h.username)) = lower(trim(t.username)) "
            "LIMIT 1"
        )
    ).scalar()
    if collisions is not None:
        raise RuntimeError(
            "Cannot add global staff username reservations: an HR account and a "
            "Technical Support account already share a normalized username. "
            "Resolve the collision manually before applying this migration."
        )

    # Alembic's Operations context does not apply SQLite autoincrement to an
    # INSERT ... SELECT, so assign ids explicitly in a deterministic order.
    hr_rows = connection.execute(
        sa.text("SELECT username, id FROM hr_users ORDER BY id")
    ).all()
    technical_rows = connection.execute(
        sa.text("SELECT username, id FROM technical_users ORDER BY id")
    ).all()
    reservation_id = 1
    for username, hr_user_id in hr_rows:
        connection.execute(
            sa.text(
                "INSERT INTO staff_username_reservations "
                "(id, username, normalized_username, owner, hr_user_id, "
                "technical_user_id) VALUES (:id, :username, :normalized, 'HR', "
                ":hr_user_id, NULL)"
            ),
            {
                "id": reservation_id,
                "username": username,
                "normalized": username.strip().casefold(),
                "hr_user_id": hr_user_id,
            },
        )
        reservation_id += 1
    for username, technical_user_id in technical_rows:
        connection.execute(
            sa.text(
                "INSERT INTO staff_username_reservations "
                "(id, username, normalized_username, owner, hr_user_id, "
                "technical_user_id) VALUES (:id, :username, :normalized, "
                "'TECHNICAL_SUPPORT', NULL, :technical_user_id)"
            ),
            {
                "id": reservation_id,
                "username": username,
                "normalized": username.strip().casefold(),
                "technical_user_id": technical_user_id,
            },
        )
        reservation_id += 1


def downgrade() -> None:
    op.drop_table("staff_username_reservations")
