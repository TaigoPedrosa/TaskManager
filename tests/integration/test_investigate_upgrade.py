"""A 0.3.26 estate, at state schema 10 with a reopened failure and an open failed decision, opens
under this tm with that decision asking what tm asks now."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from support.proofs import prove_estate
from support.schemas import migrated_through_every_step
from typer.testing import CliRunner, Result

from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.db.schema import STATE_MIGRATIONS

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
runner = CliRunner()

REOPENED = "S1-P-reopened"
FAILED = "S1-P-failed"
# The failed decision's title as tm writes it, and as the tm that wrote schema 10 did.
FAILED_DECISION = "failed: investigate, or reopen with your own answer?"
SCHEMA_10_FAILED_DECISION = "failed: abandon, or investigate?"
# The options of the failed decision as the tm that wrote schema 10 offered them.
SCHEMA_10_OPTIONS = [
    {
        "key": "abandon",
        "label": "Abandon it",
        "description": "The work is dropped; anything depending on it gets its own ruling.",
        "recommended": False,
        "effect": "abandon",
        "ruling": None,
    },
    {
        "key": "investigate",
        "label": "Investigate and reopen it",
        "description": "It goes back to the start of its cycle with this answer as its note.",
        "recommended": False,
        "effect": "reopen",
        "ruling": None,
    },
]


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
        if (FAILED_DECISION in d["title"] or SCHEMA_10_FAILED_DECISION in d["title"])
        and d["status"] == "OPEN"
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
    # Each statement of a script is its own transaction: syncing them dominates the build.
    conn.execute("PRAGMA synchronous = OFF")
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
            # A table a later schema drops holds nothing the current estate could fill.
            if not have:
                continue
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


def build(root: Path) -> None:
    """A spec of two tasks failed under the owner's old rule: the first failure opened the failed
    decision. One decision is answered `investigate`, so its task is back at READY; the other is
    still open on a FAILED task."""
    ok(root, "config", "set", "max_investigations", "0")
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
    (root / "S1.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(root, "import", "--file", str(root / "S1.json"))
    prove_estate(root)
    for node_id in (REOPENED, FAILED):
        ok(root, "task", "update", node_id, "--repo", "core")
        fail_step(root, node_id)
    ok(
        root,
        "decision",
        "answer",
        decision_of(root, REOPENED)["id"],
        "--custom",
        "retry it",
    )
    ok(root, "config", "unset", "max_investigations")
    downgrade_to_schema_10(root / ".taskmanager" / "state.db")
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn:
        for node_id, raw in conn.execute(
            "SELECT id, frontmatter_json FROM nodes WHERE kind = 'decision'"
        ).fetchall():
            frontmatter = json.loads(raw)
            frontmatter["decision"]["options"] = SCHEMA_10_OPTIONS
            old = json.dumps(frontmatter)
            conn.execute("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", (old, node_id))
            conn.execute(
                "UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", (old, node_id)
            )
        conn.execute(
            "UPDATE nodes SET title = replace(title, ?, ?) WHERE kind = 'decision'",
            (FAILED_DECISION, SCHEMA_10_FAILED_DECISION),
        )
        conn.commit()
    shutil.rmtree(root / "wt")
    git(root / "core", "worktree", "prune")


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    return copied("investigate-upgrade", build, tmp_path / "estate", prove=False)


def stored(root: Path, node_id: str) -> tuple[Any, ...]:
    (row,) = rows(
        root / ".taskmanager" / "state.db",
        f"SELECT status, investigations, resume_at FROM nodes WHERE id = '{node_id}'",
    )
    return row


def test_a_schema_10_estate_is_refused_until_migrated_then_asks_its_decision_anew_and_keeps_both_fields(
    estate: Path, tmp_path: Path
) -> None:
    state_db = estate / ".taskmanager" / "state.db"
    assert rows(state_db, "PRAGMA user_version") == [(10,)]
    refused = tm(estate, "task", "list")
    assert refused.exit_code == 1
    assert "tm db migrate" in str(refused.exception)
    query = (
        "SELECT id, status, title FROM nodes WHERE kind = 'decision' "
        f"AND title = '{FAILED} {SCHEMA_10_FAILED_DECISION}'"
    )
    before = rows(state_db, query)
    assert len(before) == 1

    ok(estate, "db", "migrate")

    assert migrated_through_every_step(state_db)
    assert stored(estate, REOPENED) == ("READY", 1, None)
    assert stored(estate, FAILED) == ("FAILED", 0, None)
    ((_, status, title, raw),) = rows(
        state_db,
        f"SELECT id, status, title, frontmatter_json FROM nodes WHERE id = '{before[0][0]}'",
    )
    assert (status, title) == ("OPEN", f"{FAILED} {FAILED_DECISION}")
    assert [o["key"] for o in json.loads(raw)["decision"]["options"]] == ["investigate"]
    assert decision_of(estate, FAILED)["id"] == before[0][0]
    found = ok(estate, "wave", "discover", "--spec", "S1", "--session", "sess-2")
    assert REOPENED in found.stdout
    assert FAILED not in found.stdout
    assert "investigate" not in found.stdout

    out = tmp_path / "export"
    ok(estate, "export", str(out))
    tasks = {t["id"]: t for t in json.loads((out / "S1-P.json").read_text())["plans"][0]["tasks"]}
    assert (tasks[REOPENED]["investigations"], tasks[REOPENED]["resume_at"]) == (1, None)
    assert (tasks[FAILED]["investigations"], tasks[FAILED]["resume_at"]) == (0, None)
    dest = based(tmp_path / "restored")
    ok(dest, "restore", str(out))
    assert stored(dest, REOPENED) == ("READY", 1, None)
    assert stored(dest, FAILED) == ("FAILED", 0, None)

    fail_step(estate, REOPENED)

    assert stored(estate, REOPENED) == ("FAILED", 1, None)
    assert decision_of(estate, REOPENED)["status"] == "OPEN"
    assert len(open_decisions(estate)) == 2
