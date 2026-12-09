import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.schemas import before_schema_24, before_schema_25
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.status import JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.schema import STATE_SCHEMA_VERSION

JOB_COLUMNS = {"started_at", "ended_at", "phases_json"}
RESULT_COLUMNS = {"started_at", "seconds"}
STORED_AT = "2026-12-01 10:00:00"


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def stored_estate(estate: Path, version: int) -> sqlite3.Connection:
    """The estate taken back to `version`, holding a live lease, a landed job and a result row
    written in that schema."""
    conn = sqlite3.connect(estate / ".taskmanager" / "state.db")
    conn.execute("INSERT INTO nodes (id, kind, title, status) VALUES ('T', 'task', 'T', 'READY')")
    conn.execute(
        "INSERT INTO leases (task_id, agent_id, session_id, worktree_path, branch_name, "
        "acquired_at, last_heartbeat, ttl_seconds, action, model, token) "
        "VALUES ('T', 'agent', 's', '/wt/T', 'tm/T', ?, ?, 3600, 'implement', 'standard', 'tok')",
        (STORED_AT, datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.execute(
        "INSERT INTO file_locks (file_path, task_id) VALUES ('src/a.py', 'T')",
    )
    conn.execute("DELETE FROM jobs")
    before_schema_25(conn)
    conn.execute(
        "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat, result_json) "
        "VALUES ('land-1', 'land', 'T', 'core', 'main', 'succeeded', 'verify', ?, "
        '\'{"next": "done"}\')',
        (STORED_AT,),
    )
    if version == 23:
        before_schema_24(conn)
        conn.execute(
            "INSERT INTO verification_results (node_id, row_key, commit_sha, on_own_branch, "
            "passed, timed_out, ran_at, ran_by) VALUES ('T', 'k', 'abc', 1, 1, 0, ?, 'land-1')",
            (STORED_AT,),
        )
    else:
        conn.execute(
            "INSERT INTO verification_results (node_id, row_key, commit_sha, on_own_branch, "
            "passed, timed_out, ran_at, ran_by, started_at, seconds) "
            "VALUES ('T', 'k', 'abc', 1, 1, 0, ?, 'land-1', NULL, NULL)",
            (STORED_AT,),
        )
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    return conn


@pytest.mark.parametrize("version", [23, 24])
def test_a_migration_keeps_a_live_lease_whole_and_a_stored_land_job_readable(
    estate: Path, version: int
) -> None:
    conn = stored_estate(estate, version)
    lease = conn.execute("SELECT * FROM leases").fetchall()
    locks = conn.execute("SELECT * FROM file_locks").fetchall()
    assert JOB_COLUMNS.isdisjoint(columns(conn, "jobs"))
    assert RESULT_COLUMNS.isdisjoint(columns(conn, "verification_results")) == (version == 23)
    conn.close()

    done = CliRunner().invoke(app, ["db", "migrate", "-C", str(estate)])

    assert done.exit_code == 0, done.output
    state = estate / ".taskmanager" / "state.db"
    conn = sqlite3.connect(state)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == STATE_SCHEMA_VERSION
        assert conn.execute("SELECT * FROM leases").fetchall() == lease
        assert conn.execute("SELECT * FROM file_locks").fetchall() == locks
        assert JOB_COLUMNS <= columns(conn, "jobs")
        assert RESULT_COLUMNS <= columns(conn, "verification_results")
        result = conn.execute(
            "SELECT commit_sha, passed, ran_by, started_at, seconds FROM verification_results"
        ).fetchall()
    finally:
        conn.close()
    assert result == [("abc", 1, "land-1", None, None)]
    job = JobRepository(DatabaseManager(estate / ".taskmanager")).get("land-1")
    assert job is not None
    assert (job.state, job.step, job.result) == (JobState.SUCCEEDED, "verify", {"next": "done"})
    assert (job.started_at, job.ended_at, job.phases) == (None, None, [])
