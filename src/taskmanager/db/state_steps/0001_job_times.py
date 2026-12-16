"""A job's start, end and the phases a landing ran through."""

import sqlite3
from typing import Final

KIND: Final = "add"
LEGACY_VERSION: Final = 25


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE jobs ADD COLUMN started_at TIMESTAMP")
    conn.execute("ALTER TABLE jobs ADD COLUMN ended_at TIMESTAMP")
    conn.execute("ALTER TABLE jobs ADD COLUMN phases_json TEXT NOT NULL DEFAULT '[]'")
