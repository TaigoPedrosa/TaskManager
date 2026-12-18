"""A current estate taken back to an older state schema, for a test that migrates it forward."""

import importlib
import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from taskmanager.db import state_registry
from taskmanager.db.schema import _CHECKS_BODY_SQL, _CHECKS_TRIGGERS_SQL
from taskmanager.db.state_registry import Step, rebuild_table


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


def _without_merge_words(conn: sqlite3.Connection) -> None:
    """`nodes` as it is now with COMPLETED for DONE and LANDED back among its statuses and no
    `review_counted` or `resync_json`, so a test that already took a column out of it keeps the
    column out, the repository order as `land_order` and the spec's branch as the frontmatter key `land_on`,
    `jobs` with its `land` kind and the steps it had and its sync units without their gate, and
    the condition stage and finding source `landing` where they say `merge`."""
    step = importlib.import_module("taskmanager.db.state_steps.0005_merge_words")
    for table, column, triggers in (
        ("node_conditions", "stage", step.NODE_KEYED_TRIGGERS_SQL.format(table="node_conditions")),
        ("node_findings", "source", step.NODE_KEYED_TRIGGERS_SQL.format(table="node_findings")),
        ("node_relations", "stage", step.RELATIONS_TRIGGERS_SQL),
        ("external_relations", "stage", ""),
    ):
        held = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()
        if held is None:
            continue
        rebuild_table(
            conn,
            table,
            held[0][held[0].index("(") + 1 : held[0].rindex(")")].replace("'merge')", "'landing')"),
            {column: f"CASE {column} WHEN 'merge' THEN 'landing' ELSE {column} END"},
        )
        if triggers:
            state_registry.run_script(conn, triggers)
    conn.execute("ALTER TABLE nodes DROP COLUMN review_counted")
    conn.execute("ALTER TABLE nodes DROP COLUMN resync_json")
    (sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'nodes'").fetchone()
    rebuild_table(
        conn,
        "nodes",
        sql[sql.index("(") + 1 : sql.rindex(")")]
        .replace("'INVESTIGATING', 'DONE'", "'INVESTIGATING', 'LANDED', 'COMPLETED'")
        .replace("'FIXED', 'FAILED')", "'FIXED', 'LANDED', 'FAILED')")
        .replace("'FIXED'))", "'FIXED', 'LANDED'))"),
        {"status": "CASE status WHEN 'DONE' THEN 'COMPLETED' ELSE status END"},
    )
    conn.execute(step.NODES_REV_TRIGGER_SQL)
    conn.execute("ALTER TABLE nodes RENAME COLUMN merge_order TO land_order")
    for node_id, raw in conn.execute(
        "SELECT id, frontmatter_json FROM nodes WHERE frontmatter_json LIKE '%merge_on%'"
    ).fetchall():
        frontmatter = json.loads(raw)
        old = json.dumps({("land_on" if k == "merge_on" else k): v for k, v in frontmatter.items()})
        conn.execute("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", (old, node_id))
        conn.execute("UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", (old, node_id))
    (jobs_sql,) = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'jobs'").fetchone()
    rebuild_table(
        conn,
        "jobs",
        jobs_sql[jobs_sql.index("(") + 1 : jobs_sql.rindex(")")].replace(
            "'merge', 'sync'", "'land', 'sync'"
        ),
        {
            "kind": "CASE kind WHEN 'merge' THEN 'land' ELSE kind END",
            "step": "CASE WHEN kind = 'merge' THEN CASE step WHEN 'merge-ref' THEN 'start' "
            "WHEN 'checks' THEN 'gate' WHEN 'merge' THEN 'push' ELSE step END ELSE step END",
        },
    )
    conn.execute(step.JOBS_INDEX_SQL)
    for job_id, raw in conn.execute(
        "SELECT id, result_json FROM jobs "
        "WHERE kind = 'sync' AND json_type(result_json, '$.units') = 'array'"
    ).fetchall():
        result = json.loads(raw)
        result["units"] = [unit[:3] for unit in result["units"]]
        conn.execute("UPDATE jobs SET result_json = ? WHERE id = ?", (json.dumps(result), job_id))


def _keeps_the_lists(conn: sqlite3.Connection) -> None:
    """A list it rewrote is a list an older tm reads as well, so nothing goes back."""


def _keeps_the_decisions(conn: sqlite3.Connection) -> None:
    """A database the tests take back holds no decision the step rewrote."""


def _keeps_the_guide_files(conn: sqlite3.Connection) -> None:
    """A database the tests take back holds no guide node to put back."""


# What takes each state step's change back out; a step this table lacks fails every test that
# builds an older estate, until its undo is written here.
_UNDO: dict[str, Callable[[sqlite3.Connection], None]] = {
    "0001_result_timing": _without_result_timing,
    "0001_job_times": _without_job_times,
    "0002_lock_rows": _without_lock_rows,
    "0003_declared_files_lists": _keeps_the_lists,
    "0004_normal_key_paths": _keeps_the_lists,
    "0005_merge_words": _without_merge_words,
    "0006_effects_take_dependents": _keeps_the_decisions,
    "0007_failed_decision_investigates": _keeps_the_decisions,
    "0008_guide_files": _keeps_the_guide_files,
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
