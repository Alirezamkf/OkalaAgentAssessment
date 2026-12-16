"""Shared SQLite compatibility for test schemas that model the users table.

A number of focused tests create a deliberately partial SQLite schema with raw
DDL instead of using the ORM metadata. Keep those lightweight schemas usable
when a new nullable users column is added to the production model.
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


def _add_optional_telegram_key_column(
    connection, cursor, statement, _parameters, _context, _executemany
) -> None:
    """Bring a raw-SQL SQLite users fixture up to the current nullable model."""
    if connection.dialect.name != "sqlite" or not _CREATE_USERS_TABLE.match(statement):
        return

    cursor.execute("PRAGMA table_info(users)")
    existing_columns = {row[1] for row in cursor.fetchall()}
    if "telegram_access_key_hash" not in existing_columns:
        cursor.execute(
            "ALTER TABLE users "
            "ADD COLUMN telegram_access_key_hash VARCHAR(64) NULL"
        )


@pytest.fixture(autouse=True)
def sqlite_users_schema_compatibility(request):
    """Add the nullable model column to ad-hoc SQLite test schemas.

    Migration tests intentionally construct historical schemas and must remain
    untouched so they continue to verify the migration chain itself.
    """
    if "migration" in request.node.nodeid.lower():
        yield
        return

    event.listen(Engine, "after_cursor_execute", _add_optional_telegram_key_column)
    try:
        yield
    finally:
        event.remove(Engine, "after_cursor_execute", _add_optional_telegram_key_column)
