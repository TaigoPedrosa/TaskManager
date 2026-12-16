"""A spec with one plan and two tasks run to Done through the real CLI on a `tm init` estate,
whose web body `tests/web/merge_done_seam.test.mjs` then draws."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.closing import closed_with_test
from support.owned import owned_args
from support.proofs import prove_estate
from typer.testing import CliRunner, Result

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.merge import MergeJobs
from taskmanager.web.static_export import export_static_html

runner = CliRunner()
SPEC = "W1"
PLAN = f"{SPEC}-P"
TASKS = (f"{PLAN}-a", f"{PLAN}-b")
BODY = Path(__file__).parents[2] / ".pytest_cache" / "merge_done_body.json"
STATIC_DATA = re.compile(r"<script>window\.STATIC_DATA = (.*?);</script>", re.DOTALL)


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", SPEC, "--slug", SPEC, "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", SPEC, "--slug", "P", "--no-review")
    for name in ("a", "b"):
        ok(
            root,
            *("task", "add", name, "--plan", PLAN, "--slug", name, "--repo", "core"),
            *("--set", f'declared_files=["{name}.py"]', "--no-review", "--no-fix"),
        )
    prove_estate(root)


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; `run` in this one stands in for it.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    return copied("web-merge-done", build, tmp_path / "estate")


def start(root: Path, node: str, action: str) -> dict[str, Any]:
    res = tm(root, "task", "start", node, "--agent", "agent-a", "--session", "sess-1")
    assert res.exit_code == 0, res.output
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    assert step["action"] == action, step
    return step


def implement(root: Path, node: str) -> None:
    worktree = Path(start(root, node, "implement")["worktree"])
    (worktree / f"{node.rsplit('-', 1)[1]}.py").write_text("x = 1\n")
    for args in (["add", "-A"], ["commit", "-q", "-m", "work"]):
        subprocess.run(["git", *args], cwd=worktree, check=True, capture_output=True)
    ok(root, "task", "complete", node)


def merge(root: Path, node: str) -> None:
    job = start(root, node, "merge")["job"]
    merger = MergeJobs.open(root)
    closed_with_test(merger.claims)
    merger.run(job)
    state = json.loads(ok(root, "job", "status", job).stdout)["state"]
    assert state == "succeeded", ok(root, "job", "status", job).stdout


def test_a_spec_the_cli_ran_to_done_reads_done_in_the_web_body(root: Path, tmp_path: Path) -> None:
    for task in TASKS:
        implement(root, task)
        merge(root, task)
    merge(root, PLAN)
    merge(root, SPEC)

    page = tmp_path / "export.html"
    export_static_html(root, page)
    found = STATIC_DATA.search(page.read_text(encoding="utf-8"))
    assert found is not None
    body = json.loads(found.group(1))
    BODY.parent.mkdir(parents=True, exist_ok=True)
    BODY.write_text(json.dumps(body), encoding="utf-8")

    nodes = body["estate"]["nodes"]
    assert {i: nodes[i]["status"] for i in (SPEC, PLAN, *TASKS)} == dict.fromkeys(
        (SPEC, PLAN, *TASKS), "DONE"
    )
    merged = {r["node"] for r in body["estate"]["runs"] if r["step"] == "merge"}
    assert merged == {SPEC, PLAN, *TASKS}
    for node in (SPEC, PLAN, *TASKS):
        steps = [s for s in body["bodies"][node]["steps"] if s["action"] == "merge"]
        assert [s["to"] for s in steps] == ["DONE"], node
