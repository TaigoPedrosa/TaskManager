import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.closing import closed_with_test
from support.schemas import pre_registry, without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.state_registry import applied_through, steps

JOB_COLUMNS = {"started_at", "ended_at", "phases_json"}
RESULT_COLUMNS = {"started_at", "seconds"}
STORED_AT = "2026-12-01 10:00:00"
JOBS_STEPS = ("0001_job_times", "0005_merge_words")


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def stored_estate(estate: Path, version: int | None) -> sqlite3.Connection:
    """The estate taken back to pre-registry schema `version`, or with None to a registry one
    lacking the steps that rewrite `jobs`, holding a live lease, a land job and a result row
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
        "INSERT INTO file_locks (domain, file_path, task_id, lock_type) "
        "VALUES ('TOP:main', 'src/a.py', 'T', 'exclusive')",
    )
    conn.execute("DELETE FROM jobs")
    if version is None:
        for name in reversed(JOBS_STEPS):
            without_step(conn, name)
    else:
        pre_registry(conn, version)
    conn.execute(
        "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat, result_json) "
        "VALUES ('land-1', 'land', 'T', 'core', 'main', 'succeeded', 'verify', ?, "
        '\'{"next": "done"}\')',
        (STORED_AT,),
    )
    if version == 23:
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
    conn.commit()
    return conn


@pytest.mark.parametrize("version", [23, 24, None])
def test_a_migration_keeps_a_live_lease_whole_and_a_stored_land_job_readable(
    estate: Path, version: int | None
) -> None:
    conn = stored_estate(estate, version)
    lease = conn.execute("SELECT * FROM leases").fetchall()
    locks = conn.execute("SELECT file_path, task_id FROM file_locks").fetchall()
    assert JOB_COLUMNS.isdisjoint(columns(conn, "jobs"))
    assert RESULT_COLUMNS.isdisjoint(columns(conn, "verification_results")) == (version == 23)
    conn.close()

    done = CliRunner().invoke(app, ["db", "migrate", "-C", str(estate)])

    assert done.exit_code == 0, done.output
    took = [line for line in done.output.splitlines() if "took the state step" in line]
    lacked = [
        s.name
        for s in steps()
        if s.name in JOBS_STEPS
        or (version is not None and (s.legacy_version is None or s.legacy_version > version))
    ]
    assert took == [f"state.db took the state step {name}" for name in lacked]
    state = estate / ".taskmanager" / "state.db"
    conn = sqlite3.connect(state)
    try:
        assert applied_through(conn, "0001_job_times")
        assert applied_through(conn, "0001_result_timing")
        assert conn.execute("SELECT * FROM leases").fetchall() == lease
        assert conn.execute("SELECT file_path, task_id FROM file_locks").fetchall() == locks
        assert JOB_COLUMNS <= columns(conn, "jobs")
        assert RESULT_COLUMNS <= columns(conn, "verification_results")
        result = conn.execute(
            "SELECT commit_sha, passed, ran_by, started_at, seconds FROM verification_results"
        ).fetchall()
    finally:
        conn.close()
    assert result == [("abc", 1, "land-1", None, None)]
    job = JobRepository(closed_with_test(DatabaseManager(estate / ".taskmanager"))).get("land-1")
    assert job is not None
    assert (job.kind, job.state, job.step, job.result) == (
        JobKind.MERGE,
        JobState.SUCCEEDED,
        "merge",
        {"next": "done"},
    )
    assert (job.started_at, job.ended_at, job.phases) == (None, None, [])
