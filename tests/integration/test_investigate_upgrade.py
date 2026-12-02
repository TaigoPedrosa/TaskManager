"""A 0.3.26 estate, at state schema 10 with a reopened failure and an open failed decision, opens
under this tm without changing what the owner has to answer."""

import json
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from taskmanager.cli.main import app
from taskmanager.db.schema import STATE_MIGRATIONS, STATE_SCHEMA_VERSION

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
runner = CliRunner()

REOPENED = "S1-P-reopened"
FAILED = "S1-P-failed"
FAILED_DECISION = "failed: abandon, or investigate?"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def core_repo(root: Path) -> None:
    origin = root / "core.git"
    git(root, "init", "--bare", "-b", "main", str(origin))
    git(root, "clone", str(origin), str(root / "core"))
    work = root / "core"
    git(work, "config", "user.email", "ci@example.com")
    git(work, "config", "user.name", "CI")
    git(work, "commit", "--allow-empty", "-m", "init")
    git(work, "push", "origin", "HEAD:main")
    git(work, "fetch", "origin")


def fail_step(root: Path, node_id: str) -> None:
    """The step failures that stop a node at `max_step_failures`."""
    for _ in range(3):
        claim = ok(
            root,
            "task",
            "start",
            node_id,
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
        token = json.loads(claim.stdout)["token"]
        ok(root, "task", "release", node_id, "--agent", "agent-a", "--token", token)


def open_decisions(root: Path) -> list[dict[str, Any]]:
    listed = ok(root, "decision", "list", "--json")
    return [
        d
        for d in json.loads(listed.stdout)
        if FAILED_DECISION in d["title"] and d["status"] == "OPEN"
    ]


def decision_of(root: Path, node_id: str) -> dict[str, Any]:
    (found,) = [d for d in open_decisions(root) if d["title"].startswith(node_id)]
    return found


def rows(db_file: Path, query: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(db_file)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def downgrade_to_schema_10(db_file: Path) -> None:
    """Replaces the state file with a schema-10 one holding every row the current tm wrote, as
    far as schema 10 has a column for it: the shape 0.3.26 leaves on disk."""
    old = db_file.with_name("schema10.db")
    conn = sqlite3.connect(old)
    try:
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        for version in range(2, 10):
            script = STATE_MIGRATIONS[version]
            assert isinstance(script, str)
            conn.executescript(script)
        rewrite = STATE_MIGRATIONS[10]
        assert callable(rewrite)
        rewrite(conn)
        conn.commit()
        conn.execute("ATTACH DATABASE ? AS cur", (str(db_file),))
        tables = [
            name
            for (name,) in conn.execute(
                "SELECT name FROM main.sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'nodes_fts_%'"
            ).fetchall()
        ]
        for table in tables:
            have = {r[1] for r in conn.execute(f"PRAGMA cur.table_info({table})")}
            columns = [r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")]
            shared = ", ".join(c for c in columns if c in have)
            if table == "nodes":
                shared = "rowid, " + shared
            conn.execute(f"INSERT INTO main.{table} ({shared}) SELECT {shared} FROM cur.{table}")
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
        conn.execute("DETACH DATABASE cur")
    finally:
        conn.close()
    for leftover in db_file.parent.glob("state.db*"):
        leftover.unlink()
    old.rename(db_file)


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    """A spec of two tasks failed under the owner's old rule: the first failure opened the failed
    decision. One decision is answered `investigate`, so its task is back at READY; the other is
    still open on a FAILED task."""
    core_repo(tmp_path)
    ok(tmp_path, "init")
    ok(tmp_path, "config", "set", "repos.core.gates.main.command", "true")
    ok(tmp_path, "config", "set", "max_investigations", "0")
    doc = {
        "spec": {"id": "S1", "title": "S1"},
        "plans": [
            {
                "id": "S1-P",
                "title": "P",
                "tasks": [{"id": REOPENED, "title": "r"}, {"id": FAILED, "title": "f"}],
            }
        ],
    }
    (tmp_path / "S1.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(tmp_path, "import", "--file", str(tmp_path / "S1.json"))
    for node_id in (REOPENED, FAILED):
        ok(tmp_path, "task", "update", node_id, "--repo", "core")
        fail_step(tmp_path, node_id)
    ok(
        tmp_path,
        "decision",
        "answer",
        decision_of(tmp_path, REOPENED)["id"],
        "--option",
        "investigate",
    )
    ok(tmp_path, "config", "unset", "max_investigations")
    downgrade_to_schema_10(tmp_path / ".taskmanager" / "state.db")
    return tmp_path


def stored(root: Path, node_id: str) -> tuple[Any, ...]:
    (row,) = rows(
        root / ".taskmanager" / "state.db",
        f"SELECT status, investigations, resume_at FROM nodes WHERE id = '{node_id}'",
    )
    return row


def test_a_schema_10_estate_is_refused_until_migrated_then_counts_the_reopened_failure(
    estate: Path,
) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    assert rows(state_db, "PRAGMA user_version") == [(10,)]
    refused = tm(estate, "task", "list")
    assert refused.exit_code == 1
    assert "tm db migrate" in str(refused.exception)

    ok(estate, "db", "migrate")

    assert rows(state_db, "PRAGMA user_version") == [(STATE_SCHEMA_VERSION,)] == [(11,)]
    assert stored(estate, REOPENED) == ("READY", 1, None)
    assert stored(estate, FAILED) == ("FAILED", 0, None)


def test_the_failed_node_keeps_its_open_decision_and_discovery_offers_no_investigation(
    estate: Path,
) -> None:
    query = (
        "SELECT id, status, title FROM nodes WHERE kind = 'decision' "
        f"AND title = '{FAILED} {FAILED_DECISION}'"
    )
    before = rows(estate / ".taskmanager" / "state.db", query)
    assert len(before) == 1
    ok(estate, "db", "migrate")

    assert rows(estate / ".taskmanager" / "state.db", query) == before
    assert before[0][1] == "OPEN"
    assert decision_of(estate, FAILED)["id"] == before[0][0]
    found = ok(estate, "wave", "discover", "--spec", "S1", "--session", "sess-2", "--slots", "5")
    assert REOPENED in found.stdout
    assert FAILED not in found.stdout
    assert "investigate" not in found.stdout


def test_the_reopened_nodes_next_failure_opens_the_failed_decision(estate: Path) -> None:
    ok(estate, "db", "migrate")
    fail_step(estate, REOPENED)

    assert stored(estate, REOPENED) == ("FAILED", 1, None)
    assert decision_of(estate, REOPENED)["status"] == "OPEN"
    assert len(open_decisions(estate)) == 2


def test_export_then_restore_of_the_upgraded_estate_keeps_both_fields(
    estate: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    ok(estate, "db", "migrate")
    out = tmp_path_factory.mktemp("export")
    ok(estate, "export", str(out))
    tasks = {t["id"]: t for t in json.loads((out / "S1-P.json").read_text())["plans"][0]["tasks"]}
    assert (tasks[REOPENED]["investigations"], tasks[REOPENED]["resume_at"]) == (1, None)
    assert (tasks[FAILED]["investigations"], tasks[FAILED]["resume_at"]) == (0, None)

    dest = tmp_path_factory.mktemp("restored")
    core_repo(dest)
    ok(dest, "restore", str(out))
    assert stored(dest, REOPENED) == ("READY", 1, None)
    assert stored(dest, FAILED) == ("FAILED", 0, None)
