"""A finding keeps the tip its branch stood at when it was filed, and only a commit made after that
tip closes it. The tip reaches `tm finding list`, `tm task get --json`, the web body, export and
restore; a finding filed before tips were kept closes as before."""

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
from fastapi.testclient import TestClient
from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from lifecycle_estate import add, make_estate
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

from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Finding
from taskmanager.core.status import Severity, Status
from taskmanager.db.schema import STATE_SCHEMA_SQL, STATE_SCHEMA_VERSION
from taskmanager.engine.claims.findings import _hash_of, filed_tips
from taskmanager.web.app import create_app

TASK = "S1-P1-a"
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def refused(root: Path, *args: str) -> str:
    res = tm(root, *args)
    assert res.exit_code != 0, res.output
    return " ".join(res.output.split())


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
    return copied("finding-tip", build, tmp_path / "estate")


def claim(root: Path, agent: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", agent, "--session", "s").stdout
    )
    return step


def committed(root: Path, worktree: Path, name: str, value: str = "True") -> str:
    """A commit on the step's branch setting `name` to `value`, declared so the close accepts
    it."""
    (worktree / name).write_text(f"{name} = {value}\n")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", f"change {name}")
    ok(root, "task", "update", TASK, "--set", f'declared_files=["{name}"]')
    return git(worktree, "rev-parse", "HEAD")


def rejected(root: Path) -> tuple[str, str]:
    """`TASK` implemented in two commits, then rejected by a review raising one blocking finding;
    the implement step's two commits."""
    step = claim(root, "impl")
    assert step["action"] == "implement"
    worktree = Path(step["worktree"])
    first = committed(root, worktree, "a.py")
    tip = committed(root, worktree, "a.py", "False")
    ok(root, "task", "complete", TASK)
    assert claim(root, "rev-1")["action"] == "review"
    ok(root, "finding", "add", TASK, "--at", "core/a.py:read", "--breaks", "b", "--blocking")
    ok(root, "task", "review", TASK, "--reject")
    return first, tip


def listed(root: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = yaml.safe_load(ok(root, "finding", "list", TASK, "--yaml").stdout)
    return rows


def test_a_finding_keeps_the_tip_it_was_filed_against_and_every_reader_shows_it(
    root: Path,
) -> None:
    _, tip = rejected(root)

    assert [f["tip"] for f in listed(root)] == [{"core": tip}]
    got = json.loads(ok(root, "task", "get", TASK, "--json").stdout)
    assert [(f["number"], f["tip"]) for f in got["findings"]] == [(1, {"core": tip})]
    body = TestClient(create_app(root)).get(f"/api/nodes/{TASK}").json()
    assert [f["tip"] for f in body["findings"]] == [{"core": tip}]


def test_a_close_with_the_filed_tip_or_an_earlier_commit_is_refused_naming_the_tip(
    root: Path,
) -> None:
    first, tip = rejected(root)
    worktree = Path(claim(root, "fix-1")["worktree"])

    for held in (tip, first):
        said = refused(root, "finding", "close", TASK, "1", "--commit", held)
        assert f"{TASK} #1 was filed against at tip {tip} in core" in said
        assert f"'{held}' is {held}" in said
    assert [f["state"] for f in listed(root)] == ["open"]

    fixed = committed(root, worktree, "b.py")
    ok(root, "finding", "close", TASK, "1", "--commit", fixed)
    assert [(f["state"], f["answer"]) for f in listed(root)] == [("closed", fixed)]


def test_export_and_restore_keep_each_findings_tip(root: Path, tmp_path: Path) -> None:
    _, tip = rejected(root)
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "S1-P1.json").read_text())
    [task] = [t for t in doc["plans"][0]["tasks"] if t["id"] == TASK]
    assert [f["tip"] for f in task["findings"]] == [{"core": tip}]

    restored = based(tmp_path / "restored")
    ok(restored, "restore", str(dump))

    assert [f["tip"] for f in listed(restored)] == [{"core": tip}]


def test_a_restore_refuses_a_malformed_tip_naming_its_node(root: Path, tmp_path: Path) -> None:
    rejected(root)
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "S1-P1.json").read_text())
    [task] = [t for t in doc["plans"][0]["tasks"] if t["id"] == TASK]
    task["findings"][0]["tip"] = "not by repository"
    (dump / "S1-P1.json").write_text(json.dumps(doc))

    said = refused(based(tmp_path / "restored"), "restore", str(dump))

    assert f"finding on '{TASK}'" in said


def test_a_landing_finding_keeps_the_tip_its_branch_stood_at(root: Path) -> None:
    step = claim(root, "impl")
    tip = committed(root, Path(step["worktree"]), "a.py")
    ok(root, "task", "complete", TASK)
    claims = _claims(root)
    with claims.nodes.transaction():
        node = claims.node(TASK)
        claims.nodes.save_node(
            node.model_copy(update={"status": Status.MERGING, "claimed_from": Status.IMPLEMENTED})
        )

    claims.landing_failed(TASK, "the gate fails on a.py")

    [finding] = listed(root)
    assert (finding["source"], finding["tip"]) == ("landing", {"core": tip})


def test_a_review_of_landed_code_files_its_finding_against_the_target_it_landed_on(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", review=True, fix=True, status=Status.LANDED)
    add(claims, "P-a", parent="P", review=False, fix=False, status=Status.COMPLETED)
    assert claims.start("P", "reviewer", "s1").action == "review"

    ok(claims.root, "finding", "add", "P", "--at", "api/a.py:f", "--breaks", "b", "--minor")

    target = git(claims.root / "api", "rev-parse", claims.target_ref("P", "api"))
    [finding] = claims.nodes.get_findings("P")
    assert finding.tip == {"api": target}


def test_a_review_of_landed_code_files_against_the_target_and_a_node_with_no_branch_has_no_tip(
    root: Path,
) -> None:
    claims = _claims(root)
    git(root / "core", "branch", claims.target_ref(TASK, "core"), "origin/main")
    target = git(root / "core", "rev-parse", "origin/main")

    assert filed_tips(claims, TASK, landed=True) == {"core": target}
    assert filed_tips(claims, TASK) is None


def test_a_review_claimed_before_tips_were_kept_reads_its_findings_unchanged() -> None:
    finding = Finding(
        node_id=TASK, number=1, severity=Severity.BLOCKING, at="a", breaks="b", tip={"core": "c"}
    )
    # The shape a finding had before tips, and later rulings, were kept.
    before = finding.model_dump(mode="json", exclude={"tip", "ruling", "ruled_by"})

    assert (
        _hash_of([finding])
        == hashlib.sha256(json.dumps([before], sort_keys=True).encode()).hexdigest()
    )


def test_tm_db_migrate_from_schema_15_keeps_a_live_lease_and_closes_an_untipped_finding_as_before(
    root: Path,
) -> None:
    first, _ = rejected(root)
    step = claim(root, "fix-1")
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.execute("ALTER TABLE node_findings DROP COLUMN tip")
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
        leases = conn.execute("SELECT * FROM leases").fetchall()

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert f"from schema 15 to {STATE_SCHEMA_VERSION}" in migrated
    assert f"Kept the lease of {TASK} (fix-1)" in migrated
    fresh = sqlite3.connect(":memory:")
    try:
        fresh.executescript(STATE_SCHEMA_SQL)
        schema = "SELECT sql FROM sqlite_master WHERE name = 'node_findings'"
        with closing(sqlite3.connect(state_db)) as conn:
            assert conn.execute("SELECT * FROM leases").fetchall() == [
                (*lease, None, lease[6]) for lease in leases
            ]
            assert conn.execute(schema).fetchall() == fresh.execute(schema).fetchall()
            assert conn.execute("PRAGMA user_version").fetchone() == (STATE_SCHEMA_VERSION,)
    finally:
        fresh.close()
    assert [f["tip"] for f in listed(root)] == [None]

    ok(root, "finding", "close", TASK, "1", "--commit", first)
    assert [f["state"] for f in listed(root)] == ["closed"]
    ok(root, "task", "complete", TASK, "--agent", "fix-1", "--token", step["token"])
