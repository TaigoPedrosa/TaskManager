"""A fix that closes with a blocking finding disputed is re-reviewed on any node, sensitive or
not, and the next verdict clears what it owed."""

import json
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from integration.flow_estate import copied, quick_tm  # noqa: F401
from support.owned import owned_args
from support.schemas import (
    before_schema_18,
    before_schema_19,
    before_schema_20,
    before_schema_21,
    before_schema_24,
    before_schema_25,
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.lifecycle import Caps, Cycle, advance, next_action, reopen
from taskmanager.core.status import Action, Event, Outcome, Status
from taskmanager.db.schema import STATE_SCHEMA_SQL, STATE_SCHEMA_VERSION
from taskmanager.web.app import create_app

TASK = "S1-P1-a"
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def build(root: Path) -> None:
    """A task in the repository `core`, reviewed and fixed, and sensitive to nothing."""
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    ok(root, "task", "update", TASK, "--repo", "core")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("disputed-rereview", build, tmp_path / "estate")


def claim(root: Path, agent: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", agent, "--session", "s").stdout
    )
    return step


def got(root: Path) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", TASK, "--json").stdout)
    return doc


def body_node(root: Path) -> dict[str, Any]:
    node: dict[str, Any] = TestClient(create_app(root)).get(f"/api/nodes/{TASK}").json()["node"]
    return node


def rejected(root: Path, *findings: tuple[str, str]) -> None:
    """`TASK` implemented, then rejected by a review raising `findings`, each (severity, at)."""
    step = claim(root, "impl")
    assert step["action"] == "implement"
    git(Path(step["worktree"]), "commit", "-q", "--allow-empty", "-m", "work")
    ok(root, "task", "complete", TASK)
    assert claim(root, "rev-1")["action"] == "review"
    for severity, at in findings:
        ok(root, "finding", "add", TASK, "--at", at, "--breaks", "b", severity)
    ok(root, "task", "review", TASK, "--reject")


def committed(root: Path, worktree: str, name: str) -> str:
    """A commit on the fix's branch changing `name`, declared so the close accepts it."""
    path = Path(worktree)
    (path / name).write_text(f"{name} = True\n")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", f"change {name}")
    ok(root, "task", "update", TASK, "--set", f'declared_files=["{name}"]')
    return git(path, "rev-parse", "HEAD")


def test_a_fix_disputing_a_blocking_finding_sends_a_node_sensitive_to_nothing_to_its_rereview(
    root: Path,
) -> None:
    rejected(root, ("--blocking", "core/a.py:read"))
    assert claim(root, "fix-1")["action"] == "fix"
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "the read is scoped by its caller")
    ok(root, "task", "complete", TASK)

    doc = got(root)
    assert (doc["status"], doc["fix_disputed"], doc["next_action"]) == ("FIXED", True, "review")
    assert body_node(root)["fix_disputed"] is True

    assert claim(root, "rev-2")["action"] == "review"
    ok(root, "task", "review", TASK, "--approve", "--clean")

    doc = got(root)
    assert (doc["status"], doc["fix_disputed"], doc["next_action"]) == (
        "REVIEWED",
        False,
        "merge",
    )
    assert body_node(root)["fix_disputed"] is False


def test_a_fix_that_disputes_only_a_minor_finding_lands_without_a_rereview(root: Path) -> None:
    rejected(root, ("--blocking", "core/a.py:read"), ("--minor", "core/a.py:name"))
    worktree = claim(root, "fix-1")["worktree"]
    # Disputed first and closed after: the close is the answer that stands.
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "read first, then fixed")
    ok(root, "finding", "close", TASK, "1", "--commit", committed(root, worktree, "a.py"))
    ok(root, "finding", "dispute", TASK, "2", "--evidence", "the name is the domain's")
    ok(root, "task", "complete", TASK)

    doc = got(root)
    assert (doc["status"], doc["fix_disputed"], doc["next_action"]) == ("FIXED", False, "merge")


def test_a_dispute_a_verdict_already_read_owes_no_second_rereview(root: Path) -> None:
    rejected(root, ("--blocking", "core/a.py:read"))
    worktree = claim(root, "fix-1")["worktree"]
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "the read is scoped by its caller")
    ok(root, "task", "complete", TASK)
    assert claim(root, "rev-2")["action"] == "review"
    # The re-review lets the dispute stand and rejects on a new finding.
    ok(root, "finding", "add", TASK, "--at", "core/a.py:write", "--breaks", "b", "--blocking")
    ok(root, "task", "review", TASK, "--reject")
    assert (got(root)["status"], got(root)["fix_disputed"]) == ("FAILED", False)
    ok(root, "task", "reopen", TASK, "--note", "fix the write")
    assert claim(root, "fix-2")["action"] == "fix"
    ok(root, "finding", "close", TASK, "2", "--commit", committed(root, worktree, "b.py"))
    ok(root, "task", "complete", TASK)

    doc = got(root)
    assert (doc["status"], doc["fix_disputed"], doc["next_action"]) == ("FIXED", False, "merge")


def test_export_and_restore_carry_the_owed_rereview(root: Path, tmp_path: Path) -> None:
    rejected(root, ("--blocking", "core/a.py:read"))
    assert claim(root, "fix-1")["action"] == "fix"
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "the read is scoped by its caller")
    ok(root, "task", "complete", TASK)
    exported, fresh = tmp_path / "export", tmp_path / "fresh"
    (fresh / "core").mkdir(parents=True)
    git(fresh / "core", "init", "-q")

    ok(root, "export", str(exported))
    ok(fresh, "restore", str(exported))

    doc = got(fresh)
    assert (doc["status"], doc["fix_disputed"], doc["next_action"]) == ("FIXED", True, "review")


def test_import_refuses_a_document_stating_an_owed_rereview(root: Path, tmp_path: Path) -> None:
    document = tmp_path / "doc.json"
    document.write_text(json.dumps({"tasks": [{"id": "S-b", "title": "b", "fix_disputed": True}]}))

    res = tm(root, "import", "-f", str(document))

    assert res.exit_code == 1
    assert "task S-b: fix_disputed" in res.stderr


@pytest.mark.parametrize("fix_for", [Outcome.REJECT, Outcome.MERGE_FAILED, Outcome.APPROVE])
def test_next_action_sends_a_disputed_fix_to_review_whatever_it_answered(fix_for: Outcome) -> None:
    fixed = Cycle(status=Status.FIXED, outcome=fix_for, fix_for=fix_for)

    assert next_action(fixed) == Action.MERGE
    assert next_action(replace(fixed, fix_disputed=True)) == Action.REVIEW


def test_the_flag_survives_the_fix_close_and_any_verdict_or_reopen_clears_it() -> None:
    caps = Caps()
    fixing = Cycle(
        status=Status.FIXING,
        claimed_from=Status.REVIEWED,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        review_cycles=1,
        fix_disputed=True,
    )
    fixed = advance(fixing, Event.COMPLETE, caps)
    assert (fixed.status, fixed.fix_disputed) == (Status.FIXED, True)

    reviewing = replace(fixed, status=Status.REVIEWING, claimed_from=Status.FIXED)
    approved = advance(reviewing, Event.APPROVE, caps)
    rejected = advance(reviewing, Event.REJECT, caps)
    assert (approved.status, approved.fix_disputed) == (Status.REVIEWED, False)
    assert (rejected.status, rejected.fix_disputed) == (Status.FAILED, False)

    failed = Cycle(status=Status.FAILED, outcome=Outcome.REJECT, fix_disputed=True)
    assert reopen(failed, children_all_completed=False).fix_disputed is False


def _downgrade_to_schema_12(state_db: Path) -> None:
    conn = sqlite3.connect(state_db)
    try:
        conn.execute("ALTER TABLE nodes DROP COLUMN fix_disputed")
        conn.execute("ALTER TABLE node_relations DROP COLUMN stage")
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.execute("ALTER TABLE node_findings DROP COLUMN tip")
        conn.execute("PRAGMA user_version = 12")
        conn.commit()
    finally:
        conn.close()


def _rows(state_db: Path, query: str) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(state_db)
    try:
        return conn.execute(query).fetchall()
    finally:
        conn.close()


def test_tm_db_migrate_from_schema_12_keeps_a_live_lease_and_stores_no_dispute(
    root: Path,
) -> None:
    step = claim(root, "agent-a")
    state_db = root / ".taskmanager" / "state.db"
    _downgrade_to_schema_12(state_db)
    leases = _rows(state_db, "SELECT * FROM leases")
    assert [lease[0] for lease in leases] == [TASK]

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert f"from schema 12 to {STATE_SCHEMA_VERSION}" in migrated
    assert f"Kept the lease of {TASK} (agent-a)" in migrated
    assert _rows(state_db, "PRAGMA user_version") == [(STATE_SCHEMA_VERSION,)] == [(25,)]
    assert _rows(state_db, "SELECT * FROM leases") == [(*lease, None, lease[6]) for lease in leases]
    assert set(_rows(state_db, "SELECT fix_disputed FROM nodes")) == {(0,)}
    fresh = sqlite3.connect(":memory:")
    try:
        fresh.executescript(STATE_SCHEMA_SQL)
        schema = "SELECT sql FROM sqlite_master WHERE name = 'nodes'"
        assert _rows(state_db, schema) == fresh.execute(schema).fetchall()
    finally:
        fresh.close()
    git(Path(step["worktree"]), "commit", "-q", "--allow-empty", "-m", "work")
    ok(root, "verify", "run", TASK, "--ref", f"tm/{TASK}")
    ok(root, "task", "complete", TASK, "--agent", "agent-a", "--token", step["token"])
    assert got(root)["status"] == "IMPLEMENTED"
