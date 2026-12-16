"""Shared SQLite compatibility for test schemas that model the users table.

Some focused tests create a complete staff users table with raw SQL rather
than ORM metadata. Keep those test-only schemas aligned with nullable columns
added to the current User model, without changing deliberately partial schemas.
"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine


_CREATE_USERS_TABLE = re.compile(
    r"""^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:["`\[]?users["`\]]?)\s*\(""",
    re.IGNORECASE,
)
_REQUIRED_STAFF_COLUMNS = {
    "username",
    "password_hash",
    "first_name",
    "last_name",
    "position",
}


def _add_optional_telegram_key_column(
    connection, cursor, statement, _parameters, _context, _executemany
) -> None:
    """Add the nullable Telegram digest only to complete staff-user fixtures."""
    if connection.dialect.name != "sqlite" or not _CREATE_USERS_TABLE.match(statement):
        return

    cursor.execute("PRAGMA table_info(users)")
    existing_columns = {row[1] for row in cursor.fetchall()}
    if not _REQUIRED_STAFF_COLUMNS.issubset(existing_columns):
        return

    if "telegram_access_key_hash" not in existing_columns:
        cursor.execute(
            "ALTER TABLE users "
            "ADD COLUMN telegram_access_key_hash VARCHAR(64) NULL"
        )


@pytest.fixture(autouse=True)
def sqlite_users_schema_compatibility(request):
    """Keep ad-hoc SQLite schemas aligned except in migration-focused suites."""
    if request.path.name.endswith("_migration.py"):
        yield
        return

    event.listen(Engine, "after_cursor_execute", _add_optional_telegram_key_column)
    try:
        yield
    finally:
        event.remove(Engine, "after_cursor_execute", _add_optional_telegram_key_column)
