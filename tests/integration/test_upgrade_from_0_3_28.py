"""A 0.3.28 estate, at state schema 11 with a step in flight, migrates to this version keeping its
lease, proves every stored verification, and boots with `run_wrapper` set."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from support.proofs import prove_estate
from support.schemas import migrated_through_every_step

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.db.schema import MIGRATED_PROOF, STATE_MIGRATIONS

from .test_investigate_upgrade import downgrade_to_schema_10, ok, rows, tm

HELD = "S1-P-held"
FREE = "S1-P-free"
SCHEMA_0_3_28 = 11
LEASE_COLUMNS = (
    "task_id, agent_id, session_id, account_id, worktree_path, branch_name, acquired_at, "
    "last_heartbeat, ttl_seconds, action, review_hash, model, token"
)


def state_db(root: Path) -> Path:
    return root / ".taskmanager" / "state.db"


def build(root: Path) -> None:
    doc = {
        "spec": {"id": "S1", "title": "S1"},
        "plans": [
            {
                "id": "S1-P",
                "title": "P",
                "tasks": [{"id": HELD, "title": "held"}, {"id": FREE, "title": "free"}],
            }
        ],
    }
    (root / "S1.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(root, "import", "--file", str(root / "S1.json"))
    for node_id in (HELD, FREE):
        ok(root, "task", "update", node_id, "--repo", "core")
        ok(root, "task", "update", node_id, "--set", f'declared_files=["{node_id}.py"]')
        ok(root, "verify", "add", node_id, "-t", "file_absent", "--target", f"{node_id}.absent")
        ok(root, "verify", "add", node_id, "-t", "file_exists", "--target", f"{node_id}.py")
    prove_estate(root)
    ok(
        root,
        "task",
        "start",
        HELD,
        "--agent",
        "agent-a",
        "--session",
        "sess-1",
        "--worktree-dir",
        str(root / "wt"),
        "--harness",
        "claude-code",
        "--json",
    )
    downgrade_to_schema_10(state_db(root))
    script = STATE_MIGRATIONS[SCHEMA_0_3_28]
    assert isinstance(script, str)
    with closing(sqlite3.connect(state_db(root))) as conn:
        conn.executescript(script)
        conn.execute(f"PRAGMA user_version = {SCHEMA_0_3_28}")
        conn.commit()


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    return copied("upgrade-from-0-3-28", build, tmp_path / "estate", prove=False)


def tables(db_file: Path) -> set[str]:
    return {name for (name,) in rows(db_file, "SELECT name FROM sqlite_master WHERE type='table'")}


def columns(db_file: Path, table: str) -> list[str]:
    return [r[1] for r in rows(db_file, f"PRAGMA table_info({table})")]


def lease_rows(db_file: Path) -> list[tuple[Any, ...]]:
    return rows(db_file, f"SELECT {LEASE_COLUMNS} FROM leases ORDER BY task_id")


def test_a_0_3_28_estate_with_a_live_lease_migrates_keeping_the_lease_and_proving_every_row(
    estate: Path,
) -> None:
    db_file = state_db(estate)
    assert rows(db_file, "PRAGMA user_version") == [(SCHEMA_0_3_28,)]
    assert "verification_results" not in tables(db_file)
    assert "investigate_hash" not in columns(db_file, "leases")
    before = lease_rows(db_file)
    assert [row[0] for row in before] == [HELD]
    stored = rows(db_file, "SELECT COUNT(*) FROM node_verifications")[0][0]
    assert stored == 4

    migrated = ok(estate, "db", "migrate")

    assert f"Kept the lease of {HELD} (agent-a)" in " ".join(migrated.stdout.split())
    assert migrated_through_every_step(db_file)
    assert lease_rows(db_file) == before
    assert {"verification_results"} <= tables(db_file)
    assert {"investigate_hash", "claim_ready_at"} <= set(columns(db_file, "leases"))
    assert {"tip"} <= set(columns(db_file, "node_findings"))
    proofs = rows(
        db_file,
        "SELECT v.node_id, r.ran_by, r.passed FROM node_verifications v "
        "JOIN verification_results r ON r.node_id = v.node_id ORDER BY v.id",
    )
    assert len(proofs) == stored * 2
    assert {(ran_by, passed) for _, ran_by, passed in proofs} == {(MIGRATED_PROOF, 0)}
    held = json.loads(ok(estate, "task", "get", HELD, "--json").stdout)
    assert held["status"] == "IMPLEMENTING"
    assert json.loads(ok(estate, "task", "get", FREE, "--json").stdout)["status"] == "READY"


def test_a_migrated_estate_holds_no_task_its_planner_proved_and_claims_the_free_one(
    estate: Path,
) -> None:
    ok(estate, "db", "migrate")

    batch = json.loads(ok(estate, "wave", "discover", "--session", "sess").stdout.splitlines()[0])

    assert [c["id"] for c in batch["chosen"]] == [FREE]
    assert not batch.get("held")


def test_the_cli_boots_and_runs_guide_discover_and_verify_with_run_wrapper_set(
    estate: Path,
) -> None:
    ok(estate, "db", "migrate")
    ok(estate, "config", "set", "run_wrapper", "env")

    guide = ok(estate, "guide", "implement")
    batch = ok(estate, "wave", "discover", "--session", "sess")
    verified = tm(estate, "verify", "run", FREE, "--ref", "origin/main")

    assert "Implementing a task" in guide.stdout
    assert json.loads(batch.stdout.splitlines()[0])["chosen"]
    assert "PASS file_absent S1-P-free.absent" in verified.output
    assert "ran 2 rows" in verified.output
