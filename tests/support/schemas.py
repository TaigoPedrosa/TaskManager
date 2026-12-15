"""A current estate taken back to an older state schema, for a test that migrates it forward."""

import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from taskmanager.db import state_registry
from taskmanager.db.schema import _CHECKS_BODY_SQL, _CHECKS_TRIGGERS_SQL
from taskmanager.db.state_registry import Step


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


def _without_result_timing(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE verification_results DROP COLUMN seconds")
    conn.execute("ALTER TABLE verification_results DROP COLUMN started_at")


def _without_job_times(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE jobs DROP COLUMN phases_json")
    conn.execute("ALTER TABLE jobs DROP COLUMN ended_at")
    conn.execute("ALTER TABLE jobs DROP COLUMN started_at")


def _without_lock_rows(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE file_locks_before (file_path TEXT PRIMARY KEY, "
        "task_id TEXT NOT NULL REFERENCES leases(task_id) ON DELETE CASCADE, "
        "lock_type TEXT NOT NULL DEFAULT 'write')"
    )
    conn.execute(
        "INSERT INTO file_locks_before SELECT file_path || scope, task_id, 'write' FROM file_locks"
    )
    conn.execute("DROP TABLE file_locks")
    conn.execute("ALTER TABLE file_locks_before RENAME TO file_locks")


def _keeps_the_lists(conn: sqlite3.Connection) -> None:
    """A list it rewrote is a list an older tm reads as well, so nothing goes back."""


# What takes each state step's change back out; a step this table lacks fails every test that
# builds an older estate, until its undo is written here.
_UNDO: dict[str, Callable[[sqlite3.Connection], None]] = {
    "0001_result_timing": _without_result_timing,
    "0001_job_times": _without_job_times,
    "0002_lock_rows": _without_lock_rows,
    "0003_declared_files_lists": _keeps_the_lists,
    "0004_normal_key_paths": _keeps_the_lists,
}


def without_step(conn: sqlite3.Connection, name: str) -> None:
    """State step `name` taken back out of a registry database, its record with it."""
    _UNDO[name](conn)
    conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (name,))


def pre_registry(conn: sqlite3.Connection, version: int) -> None:
    """A registry database taken back to pre-registry schema `version`: every step that schema
    did not hold taken out, newest first, and the record of steps dropped."""
    for step in reversed(state_registry.steps()):
        if step.legacy_version is None or step.legacy_version > version:
            _UNDO[step.name](conn)
    conn.execute("DROP TABLE state_steps_applied")
    conn.execute(f"PRAGMA user_version = {version}")


# A step only a newer tm holds, and the statement that records it as applied.
NEWER_STEP = "9999_from_a_newer_tm"
TAKE_NEWER_STEP = (
    "INSERT INTO state_steps_applied (name, applied_at) "
    f"VALUES ('{NEWER_STEP}', '2026-12-01 10:00:00')"
)


def from_a_newer_tm(conn: sqlite3.Connection) -> None:
    conn.execute(TAKE_NEWER_STEP)


def extra_step(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    apply: Callable[[sqlite3.Connection], None],
) -> None:
    """This tm holding one `add` step more than it ships, applied last."""
    held = state_registry.steps()
    monkeypatch.setattr(state_registry, "steps", lambda: (*held, Step(name, "add", apply, None)))


def holds_every_step(conn: sqlite3.Connection) -> bool:
    return state_registry.applied_through(conn, state_registry.steps()[-1].name)


def migrated_through_every_step(db_file: Path) -> bool:
    conn = sqlite3.connect(db_file)
    try:
        return holds_every_step(conn)
    finally:
        conn.close()
