"""`tm db migrate` takes an estate at 0.3.30's last schema to lock rows that hold their domain,
scope and mode, and to `declared_files` lists, keeping every live lease whole."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.schema import FROZEN_STATE_VERSION
from taskmanager.db.state_registry import run_script, steps
from taskmanager.db.state_steps.baseline import BASELINE_SQL

NOW = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def tm(root: Path, *args: str) -> Any:
    done = CliRunner().invoke(app, [*args, "-C", str(root)])
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done


def rows(state_db: Path, sql: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(state_db)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def at_0_3_30(state_db: Path) -> None:
    """`state.db` rewritten at 0.3.30's last schema: a task under a plan holding a `write` row
    and a string `declared_files`, the plan's fix holding one, a task landing straight on its repository's default branch, in
    a fix, holding one and declaring its paths under `files`, and a task of a spec that lands on
    its own branch holding one."""
    state_db.unlink()
    conn = sqlite3.connect(state_db)
    try:
        run_script(conn, BASELINE_SQL)
        conn.execute(f"PRAGMA user_version = {FROZEN_STATE_VERSION}")
        conn.executemany(
            "INSERT INTO nodes (id, kind, title, status, claimed_from, merge, target_repo, "
            "frontmatter_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                ("P", "plan", "P", "FIXING", "REVIEWED", "spec", None, "{}"),
                ("S", "spec", "S", "READY", None, "spec", None, json.dumps({"land_on": "rel/1"})),
                ("S-D", "decision", "S-D", "OPEN", None, "spec", None, "{}"),
                ("S-U", "task", "S-U", "IMPLEMENTING", "READY", "spec", "core", "{}"),
                (
                    "P-T",
                    "task",
                    "P-T",
                    "IMPLEMENTING",
                    "READY",
                    "parent",
                    "core",
                    json.dumps({"declared_files": "src/a.py"}),
                ),
                (
                    "S-T",
                    "task",
                    "S-T",
                    "FIXING",
                    "REVIEWED",
                    "spec",
                    "core",
                    json.dumps({"declared_files": ["src/b.py"], "files": ["docs/g.md"]}),
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO node_relations (source_id, target_id, relation_type) "
            "VALUES (?, ?, 'contains')",
            [("P", "P-T"), ("S", "S-D"), ("S", "S-U")],
        )
        conn.executemany(
            "INSERT INTO leases (task_id, agent_id, session_id, worktree_path, branch_name, "
            "acquired_at, last_heartbeat, ttl_seconds, action, model, token) "
            "VALUES (?, ?, 's', ?, ?, ?, ?, 3600, ?, 'strong', ?)",
            [
                ("P-T", "agent-a", "/wt/P-T", "tm/P-T", NOW, NOW, "implement", "tok-a"),
                ("S-T", "agent-b", "/wt/S-T", "tm/S-T", NOW, NOW, "fix", "tok-b"),
                ("S-U", "agent-c", "/wt/S-U", "tm/S-U", NOW, NOW, "implement", "tok-c"),
                ("P", "agent-d", "/wt/P", "tm/P", NOW, NOW, "fix", "tok-d"),
            ],
        )
        conn.executemany(
            "INSERT INTO file_locks (file_path, task_id, lock_type) VALUES (?, ?, 'write')",
            [
                ("core:src/a.py", "P-T"),
                ("core:docs/g.md", "S-T"),
                ("core:src/u.py", "S-U"),
                ("core:src/p.py", "P"),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_tm_db_migrate_gives_each_lock_row_its_domain_and_mode_and_lists_declared_files(
    estate: Path,
) -> None:
    tm(estate, "config", "set", "repos.core.default_branch", "trunk")
    state_db = estate / ".taskmanager" / "state.db"
    at_0_3_30(state_db)
    leases = rows(state_db, "SELECT * FROM leases ORDER BY task_id")

    tm(estate, "db", "migrate")

    assert rows(state_db, "SELECT * FROM leases ORDER BY task_id") == leases
    assert rows(state_db, "SELECT task_id, token FROM leases ORDER BY task_id") == [
        ("P", "tok-d"),
        ("P-T", "tok-a"),
        ("S-T", "tok-b"),
        ("S-U", "tok-c"),
    ]
    assert rows(
        state_db,
        "SELECT domain, file_path, scope, task_id, lock_type FROM file_locks ORDER BY task_id",
    ) == [
        ("P", "core:src/p.py", "", "P", "exclusive"),
        ("P", "core:src/a.py", "", "P-T", "exclusive"),
        ("TOP:trunk", "core:docs/g.md", "", "S-T", "exclusive"),
        ("TOP:rel/1", "core:src/u.py", "", "S-U", "exclusive"),
    ]
    frontmatter = {
        node_id: json.loads(raw)
        for node_id, raw in rows(state_db, "SELECT id, frontmatter_json FROM nodes")
    }
    assert frontmatter == {
        "P": {},
        "S": {"merge_on": "rel/1"},
        "S-D": {},
        "S-U": {},
        "P-T": {"declared_files": ["src/a.py"]},
        "S-T": {"declared_files": ["src/b.py", "docs/g.md"]},
    }
    assert {name for (name,) in rows(state_db, "SELECT name FROM state_steps_applied")} == {
        s.name for s in steps()
    }
    listed = json.loads(tm(estate, "run", "list", "--json").stdout)
    assert [(lock["domain"], lock["task_id"]) for lock in listed["locks"]] == [
        ("P", "P-T"),
        ("P", "P"),
        ("TOP:rel/1", "S-U"),
        ("TOP:trunk", "S-T"),
    ]
    assert "Locked Files" in tm(estate, "run", "list").stdout
