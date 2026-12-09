"""tm keeps no check record and no finding rule: `tm check` and `tm finding add --rule` are refused
naming what replaces each, state migration 18 makes each finding's rule the last line of its text
and drops the checks table, keeping every lease, and a restore of an older export or archive does
the same."""

import hashlib
import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import based, copied, initialised, quick_tm  # noqa: F401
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
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Finding, Node, NodeRelation
from taskmanager.core.status import Severity, Status
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import STATE_MIGRATIONS, STATE_SCHEMA_SQL
from taskmanager.di.container import create_container
from taskmanager.engine.archive import ARCHIVE_FILE, archive_path, archive_spec
from taskmanager.engine.claims.findings import _hash_of

TASK = "S1-P1-a"
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def said(res: Result) -> str:
    return " ".join(res.output.split())


def rows(db: Path, query: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute(query).fetchall()


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    ok(root, "task", "update", TASK, "--repo", "core")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("retired-records", build, tmp_path / "estate")


def claim(root: Path, agent: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", agent, "--session", "s").stdout
    )
    return step


def reviewing(root: Path) -> dict[str, Any]:
    """`TASK` implemented in one commit and claimed for review; the review claim."""
    worktree = Path(claim(root, "impl")["worktree"])
    (worktree / "a.py").write_text("a = 1\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "a")
    ok(root, "task", "update", TASK, "--set", 'declared_files=["a.py"]')
    ok(root, "task", "complete", TASK)
    step = claim(root, "rev-1")
    assert step["action"] == "review"
    return step


@pytest.mark.parametrize(
    "argv",
    [
        ("check", "add", TASK, "--deleted", "a.py:1", "--green"),
        ("check", "list", TASK),
        ("check",),
        ("check", "add", "--help"),
    ],
    ids=["add", "list", "bare", "help"],
)
def test_tm_check_is_refused_naming_the_note_that_replaces_it(
    root: Path, argv: tuple[str, ...]
) -> None:
    res = runner.invoke(app, [*argv, "-C", str(root)])

    assert res.exit_code == 1, res.output
    assert res.stdout == ""
    assert res.stderr == (
        "`tm check` is not a command tm keeps: record a red-check deletion as one `tm note add` "
        "line. Nothing was written.\n"
    )
    events = json.loads(ok(root, "audit", "list", "--json").stdout)
    assert [e for e in events if e["command"].startswith("check")] == []


@pytest.mark.parametrize("first", [True, False], ids=["rule-first", "rule-last"])
def test_finding_add_rule_is_refused_naming_breaks_and_writes_nothing(
    root: Path, first: bool
) -> None:
    reviewing(root)
    finding = ("--at", "a.py:1", "--breaks", "it reads every tenant", "--blocking")
    rule = ("--rule", "scope by tenant")
    argv = ("finding", "add", TASK, *(rule + finding if first else finding + rule))

    res = tm(root, *argv)

    assert res.exit_code == 1, res.output
    assert res.stderr == (
        "`--rule` is not a flag tm keeps: state the rule in `--breaks`. Nothing was written.\n"
    )
    assert yaml.safe_load(ok(root, "finding", "list", TASK, "--yaml").stdout) == []


LEASE = (
    "task_id, agent_id, session_id, account_id, worktree_path, branch_name, acquired_at, "
    "last_heartbeat, ttl_seconds, action, review_hash, model, token"
)
V17_FINDING = ("node_id", "number", "source", "severity", "at", "breaks", "rule", "state", "answer")


def old_shape_hash(conn: sqlite3.Connection) -> str:
    """The findings hash a review claim stored of `TASK` while a finding still kept its rule."""
    held = conn.execute(
        f"SELECT {', '.join(V17_FINDING)} FROM node_findings WHERE node_id = ? ORDER BY number",
        (TASK,),
    ).fetchall()
    dumped = [dict(zip(V17_FINDING, row, strict=True)) for row in held]
    return hashlib.sha256(json.dumps(dumped, sort_keys=True).encode()).hexdigest()


def test_tm_db_migrate_from_schema_17_folds_each_rule_drops_the_checks_and_keeps_every_lease(
    root: Path,
) -> None:
    reviewing(root)
    for at, breaks in (("a.py:1", "reads every tenant"), ("a.py:2", "b"), ("a.py:3", "c")):
        ok(root, "finding", "add", TASK, "--at", at, "--breaks", breaks, "--blocking")
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.executemany(
            "UPDATE node_findings SET rule = ? WHERE node_id = ? AND number = ?",
            [("scope by tenant", TASK, 1), (" ", TASK, 2)],
        )
        conn.execute(
            "INSERT INTO node_checks VALUES (?, 1, 'a.py:guard', 'red', 'test_g')", (TASK,)
        )
        # The review claimed after these findings were filed; a second claimed before one of them
        # keeps the hash it stored.
        conn.execute(
            "UPDATE leases SET review_hash = ? WHERE task_id = ?", (old_shape_hash(conn), TASK)
        )
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, action, review_hash, "
            "token) VALUES ('S1-P1', 'rev-2', 's', 'tm/S1-P1', 'review', 'stale', 'tok-2')"
        )
        conn.execute("PRAGMA user_version = 17")
        conn.commit()
    leases = rows(state_db, f"SELECT {LEASE} FROM leases ORDER BY task_id")

    migrated = said(ok(root, "db", "migrate"))

    assert f"{TASK} #1: the finding's rule is now its text's last line" in migrated
    assert f"{TASK} #2" not in migrated
    assert "dropped the checks table and the 1 row(s) it held" in migrated
    findings = create_container(root).get(NodeRepository).get_findings(TASK)
    assert [f.breaks for f in findings] == ["reads every tenant\nrule: scope by tenant", "b", "c"]
    assert rows(state_db, "SELECT name FROM sqlite_master WHERE name LIKE '%check%'") == []
    with closing(sqlite3.connect(":memory:")) as fresh:
        fresh.executescript(STATE_SCHEMA_SQL)
        schema = "SELECT sql FROM sqlite_master WHERE tbl_name = 'node_findings' ORDER BY name"
        assert rows(state_db, schema) == fresh.execute(schema).fetchall()
    review_hash = LEASE.split(", ").index("review_hash")
    after = rows(state_db, f"SELECT {LEASE} FROM leases ORDER BY task_id")
    assert after[0] == leases[0]
    assert after[1][review_hash] == _hash_of(findings)
    assert [*after[1][:review_hash], *after[1][review_hash + 1 :]] == [
        *leases[1][:review_hash],
        *leases[1][review_hash + 1 :],
    ]

    # Nothing was recorded since the claim, so the review closes as clean.
    unrecorded = tm(root, "task", "review", TASK, "--reject")
    assert unrecorded.exit_code == 1
    assert f"no finding on {TASK} was recorded or reopened since the claim" in said(unrecorded)
    ok(root, "task", "review", TASK, "--clean")


def test_schema_18_on_an_estate_with_no_rule_and_no_check_changes_nothing_else() -> None:
    with (
        closing(sqlite3.connect(":memory:")) as conn,
        closing(sqlite3.connect(":memory:")) as fresh,
    ):
        conn.executescript(STATE_SCHEMA_SQL)
        fresh.executescript(STATE_SCHEMA_SQL)
        before_schema_18(conn)
        conn.execute("INSERT INTO nodes (id, kind, title) VALUES ('T', 'task', 't')")
        conn.execute(
            "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
            "VALUES ('T', 1, 'review', 'minor', 'a', 'b')"
        )
        retire = STATE_MIGRATIONS[18]
        assert callable(retire)

        done = retire(conn)

        assert done is not None and done.lines == []
        assert conn.execute("SELECT breaks FROM node_findings").fetchall() == [("b",)]
        schema = "SELECT type, name, sql FROM sqlite_master ORDER BY name"
        assert conn.execute(schema).fetchall() == fresh.execute(schema).fetchall()


def nodes_of(doc: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for p in doc.get("plans", []) for n in [p, *p.get("tasks", [])]]


def test_restore_of_an_older_export_folds_each_rule_and_skips_its_check_rows(
    root: Path, tmp_path: Path
) -> None:
    reviewing(root)
    for at in ("a.py:1", "a.py:2", "a.py:3"):
        ok(root, "finding", "add", TASK, "--at", at, "--breaks", f"{at} breaks", "--minor")
    out = tmp_path / "export"
    ok(root, "export", str(out))
    [doc_file] = [f for f in out.glob("*.json") if TASK in f.read_text(encoding="utf-8")]
    doc = json.loads(doc_file.read_text(encoding="utf-8"))
    [task] = [n for n in nodes_of(doc) if n["id"] == TASK]
    assert "checks" not in task
    assert all("rule" not in f for f in task["findings"])
    task["checks"] = [
        {"number": 1, "deleted": "a.py:g", "result": "red", "test": "test_g"},
        {"number": 2, "deleted": "a.py:h", "result": "green", "test": None},
    ]
    for finding, rule in zip(task["findings"], ("scope by tenant", None, ""), strict=True):
        finding["rule"] = rule
    doc_file.write_text(json.dumps(doc), encoding="utf-8")
    fresh = based(tmp_path / "fresh")

    restored = said(ok(fresh, "restore", str(out)))

    assert "skipped 2 check row tm no longer keeps" in restored
    assert "folded the rule of 1 finding into its text" in restored
    assert [f.breaks for f in create_container(fresh).get(NodeRepository).get_findings(TASK)] == [
        "a.py:1 breaks\nrule: scope by tenant",
        "a.py:2 breaks",
        "a.py:3 breaks",
    ]
    assert "checks" not in json.loads(ok(fresh, "task", "get", TASK, "--json").stdout)


def test_restore_of_a_current_export_says_nothing_of_retired_records(
    root: Path, tmp_path: Path
) -> None:
    reviewing(root)
    ok(root, "finding", "add", TASK, "--at", "a.py:1", "--breaks", "b", "--minor")
    out = tmp_path / "export"
    ok(root, "export", str(out))

    restored = said(ok(based(tmp_path / "fresh"), "restore", str(out)))

    assert "check row" not in restored and "folded" not in restored


def archived_estate(root: Path) -> None:
    nodes = create_container(root).get(NodeRepository)
    for node_id, kind in (("Z", NodeKind.SPEC), ("Z-T", NodeKind.TASK)):
        nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=Status.COMPLETED))
    nodes.add_relation(
        NodeRelation(source_id="Z", target_id="Z-T", relation_type=RelationType.CONTAINS)
    )
    for breaks in ("first", "second"):
        nodes.add_finding(Finding(node_id="Z-T", severity=Severity.MINOR, at="a", breaks=breaks))
    nodes.db.close()
    archive_spec(root, "Z")


@pytest.mark.parametrize("plural", [False, True], ids=["one", "two"])
def test_restore_of_an_older_archive_folds_each_rule_and_skips_its_check_rows(
    tmp_path: Path, plural: bool
) -> None:
    root = initialised(tmp_path / "estate")
    archived_estate(root)
    out = tmp_path / "export"
    ok(root, "export", str(out))
    with closing(sqlite3.connect(out / ARCHIVE_FILE)) as conn:
        before_schema_18(conn)
        conn.execute("UPDATE node_findings SET rule = 'scope by tenant'")
        if not plural:
            conn.execute("UPDATE node_findings SET rule = NULL WHERE number = 2")
        conn.execute("INSERT INTO node_checks VALUES ('Z-T', 1, 'a.py:g', 'green', NULL)")
        conn.execute("PRAGMA user_version = 17")
        conn.commit()
    fresh = initialised(tmp_path / "fresh")

    restored = said(ok(fresh, "restore", str(out)))

    folded = (
        "folded the rule of 2 findings into their text"
        if plural
        else "folded the rule of 1 finding into its text"
    )
    assert f"archive.db {folded}" in restored
    assert "archive.db skipped 1 check row tm no longer keeps" in restored
    breaks = rows(archive_path(fresh), "SELECT breaks FROM node_findings ORDER BY number")
    rule = "\nrule: scope by tenant"
    assert breaks == [("first" + rule,), ("second" + (rule if plural else ""),)]


def test_restore_of_an_older_archive_with_no_rule_and_no_check_says_nothing_of_them(
    tmp_path: Path,
) -> None:
    root = initialised(tmp_path / "estate")
    archived_estate(root)
    out = tmp_path / "export"
    ok(root, "export", str(out))
    with closing(sqlite3.connect(out / ARCHIVE_FILE)) as conn:
        before_schema_18(conn)
        conn.commit()

    restored = said(ok(initialised(tmp_path / "fresh"), "restore", str(out)))

    assert "archive.db" not in restored
    breaks = rows(archive_path(tmp_path / "fresh"), "SELECT breaks FROM node_findings")
    assert sorted(breaks) == [("first",), ("second",)]


def test_no_reader_names_a_check_or_a_rule(root: Path) -> None:
    reviewing(root)
    ok(root, "finding", "add", TASK, "--at", "a.py:1", "--breaks", "b", "--minor")

    got = json.loads(ok(root, "task", "get", TASK, "--json").stdout)
    listed = yaml.safe_load(ok(root, "finding", "list", TASK, "--yaml").stdout)
    brief = ok(root, "render", TASK, "--view", "full").stdout

    assert "checks" not in got
    assert all("rule" not in f for f in [*got["findings"], *listed])
    assert "### Checks" not in brief
