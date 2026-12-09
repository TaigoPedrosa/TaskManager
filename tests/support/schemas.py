"""A current estate taken back to an older state schema, for a test that migrates it forward."""

import sqlite3

from taskmanager.db.schema import _CHECKS_BODY_SQL, _CHECKS_TRIGGERS_SQL


def before_schema_18(conn: sqlite3.Connection) -> None:
    """The finding `rule` column and the checks table, which schema 18 drops, put back."""
    conn.execute("ALTER TABLE node_findings ADD COLUMN rule TEXT")
    conn.execute(f"CREATE TABLE node_checks ({_CHECKS_BODY_SQL}")
    conn.executescript(_CHECKS_TRIGGERS_SQL)


def before_schema_19(conn: sqlite3.Connection) -> None:
    """The lease `investigate_hash` column, which schema 19 adds, taken out."""
    conn.execute("ALTER TABLE leases DROP COLUMN investigate_hash")


def before_schema_20(conn: sqlite3.Connection) -> None:
    """The finding `ruling` and `ruled_by` columns, which schema 20 adds, taken out."""
    conn.execute("ALTER TABLE node_findings DROP COLUMN ruled_by")
    conn.execute("ALTER TABLE node_findings DROP COLUMN ruling")


def before_schema_21(conn: sqlite3.Connection) -> None:
    """The lease `claim_ready_at` column, which schema 21 adds, taken out."""
    conn.execute("ALTER TABLE leases DROP COLUMN claim_ready_at")


def before_schema_24(conn: sqlite3.Connection) -> None:
    """The result `started_at` and `seconds` columns, which schema 24 adds, taken out."""
    conn.execute("ALTER TABLE verification_results DROP COLUMN seconds")
    conn.execute("ALTER TABLE verification_results DROP COLUMN started_at")


def before_schema_25(conn: sqlite3.Connection) -> None:
    """The job `started_at`, `ended_at` and `phases_json` columns, which schema 25 adds, taken out."""
    conn.execute("ALTER TABLE jobs DROP COLUMN phases_json")
    conn.execute("ALTER TABLE jobs DROP COLUMN ended_at")
    conn.execute("ALTER TABLE jobs DROP COLUMN started_at")
