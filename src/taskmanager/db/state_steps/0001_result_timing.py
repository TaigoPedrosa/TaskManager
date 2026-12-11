"""A verification result's own start and wall seconds, null for a row that never ran."""

import sqlite3
from typing import Final

KIND: Final = "add"
LEGACY_VERSION: Final = 24


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE verification_results ADD COLUMN started_at TIMESTAMP")
    conn.execute("ALTER TABLE verification_results ADD COLUMN seconds REAL")
