"""Add global staff username reservations (Issue #245).

Revision ID: 20261130_1000
Revises: 20261129_0900
Create Date: 2026-11-30 10:00:00

Creates one shared username registry for HR and Technical Support. The unique
constraint on the normalized username makes cross-role uniqueness a database
invariant, so concurrent provisioning cannot create two accounts with the same
username. Existing accounts are backfilled first; any normalized collision
makes the migration fail safely rather than choosing an owner.
"""

from alembic import op
import sqlalchemy as sa


revision = "20261130_1000"
down_revision = "20261129_0900"
branch_labels = None
depends_on = None


def _normalize(username: str) -> str:
    """Match the application's exact normalization rule without app imports.

    ``str.strip().casefold()`` is deliberately reproduced here rather than
    using SQL ``lower(trim(...))``: casefold handles Unicode cases that lower
    does not, and the registry must use the same key as the application.
    """

    return username.strip().casefold()


def _describe(ids: list[int]) -> str:
    return ", ".join(str(identifier) for identifier in sorted(ids))


def _preflight(connection) -> None:
    """Fail before inserting anything if normalized usernames already collide.

    Detects both cross-store collisions and duplicate normalized usernames
    within a single store. The message names the account types and ids so an
    administrator can resolve the conflict; it never includes password hashes,
    tokens, or other secrets.
    """

    by_normalized: dict[str, dict[str, list[int]]] = {}
    for table, owner in (("hr_users", "HR"), ("technical_users", "TECHNICAL_SUPPORT")):
        rows = connection.execute(
            sa.text(f"SELECT username, id FROM {table} ORDER BY id")
        ).all()
        for username, account_id in rows:
            bucket = by_normalized.setdefault(_normalize(username), {})
            bucket.setdefault(owner, []).append(account_id)

    problems: list[str] = []
    for normalized, owners in sorted(by_normalized.items()):
        if len(owners) > 1:
            detail = "; ".join(
                f"{owner} account id(s) {_describe(ids)}"
                for owner, ids in sorted(owners.items())
            )
            problems.append(
                f"normalized username {normalized!r} is claimed across stores "
                f"({detail})"
            )
        for owner, ids in owners.items():
            if len(ids) > 1:
                problems.append(
                    f"normalized username {normalized!r} is claimed by multiple "
                    f"{owner} account id(s) {_describe(ids)}"
                )

    if problems:
        raise RuntimeError(
            "Cannot add global staff username reservations: existing account "
            "collisions must be resolved manually before this migration. "
            + ". ".join(problems)
            + ". No account was renamed, deleted, or reassigned."
        )


def upgrade() -> None:
    # Preflight before any DDL: a collision must leave no table and no rows.
    connection = op.get_bind()
    _preflight(connection)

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
                "normalized": _normalize(username),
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
                "normalized": _normalize(username),
                "technical_user_id": technical_user_id,
            },
        )
        reservation_id += 1

    # Explicit ids do not advance PostgreSQL's identity sequence. Without this,
    # the first normal ORM insert would reuse an id and violate the primary key.
    # pg_get_serial_sequence avoids hardcoding the generated sequence name.
    if connection.dialect.name == "postgresql":
        max_id = connection.execute(
            sa.text("SELECT COALESCE(MAX(id), 0) FROM staff_username_reservations")
        ).scalar()
        max_id = int(max_id or 0)
        connection.execute(
            sa.text(
                "SELECT setval(pg_get_serial_sequence("
                "'staff_username_reservations', 'id'), "
                ":seq_value, :is_called)"
            ),
            {"seq_value": max(max_id, 1), "is_called": max_id > 0},
        )


def downgrade() -> None:
    op.drop_table("staff_username_reservations")
