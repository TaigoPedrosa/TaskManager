"""A landing that stops for a reason only the owner clears waits on one decision on the node's
landing, counts no failed step, and lands once the owner answers `fixed`, through the real CLI on
a scratch estate."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from support.closing import closed_with_test
from support.owned import owned_args
from typer.testing import CliRunner, Result

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.landing import Landing

runner = CliRunner()
SPEC = "S1"
PLAN = "S1-P1"
NODE = f"{PLAN}-t"
AGENT = ("--agent", "agent-a")
GATE = "repos.core.gates.parent"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", SPEC, "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", SPEC, "--slug", "P1")
    ok(
        root,
        *("task", "add", "t", "--plan", PLAN, "--slug", "t", "--repo", "core"),
        *("--set", 'declared_files=["a.py"]', "--no-review", "--no-fix"),
    )


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; the test runs the job in this one.
    monkeypatch.setattr(Landing, "_launch", lambda self, job: None)
    return copied("owner-stop-flow", build, tmp_path / "estate")


def start(root: Path) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", NODE, *AGENT, "--session", "sess-1").stdout
    )
    return step


def offered(root: Path) -> str | None:
    res = ok(root, "wave", "discover", "--session", "s")
    chosen = json.loads(res.stdout.split("\n")[0])["chosen"]
    return next((str(c["action"]) for c in chosen if c["id"] == NODE), None)


def job_of(root: Path, job: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "job", "status", job).stdout)
    return doc


def open_decisions(root: Path) -> list[dict[str, Any]]:
    listed: list[dict[str, Any]] = json.loads(
        ok(root, "decision", "list", "--status", "open", "--json").stdout
    )
    return listed


def test_a_landing_stopped_for_the_owner_lands_once_the_owner_answers_fixed(root: Path) -> None:
    step = start(root)
    worktree = Path(step["worktree"])
    (worktree / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "a.py"], cwd=worktree, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "work"], cwd=worktree, check=True)
    ok(root, "task", "complete", NODE)

    landing = start(root)
    assert landing["action"] == "merge"
    ok(root, "config", "set", f"{GATE}.command", "true")
    lander = Landing.open(root)
    closed_with_test(lander.claims)
    lander.run(landing["job"])

    parked = job_of(root, landing["job"])
    assert (parked["state"], parked["result"]["reason"]) == ("needs_agent", "no gate")
    doc = json.loads(ok(root, "task", "get", NODE, "--json").stdout)
    assert doc["step_failures"] == 0
    asked = open_decisions(root)
    assert len(asked) == 1
    full = json.loads(ok(root, "decision", "get", asked[0]["id"], "--json").stdout)
    assert [o["key"] for o in full["decision"]["options"]] == ["fixed", "abandon"]
    assert full["landing_blocked"] == [NODE]
    assert full["blocked_tasks"] == [NODE]
    assert landing["job"] in full["title"]
    assert "no gate" in full["title"]
    assert offered(root) is None

    ok(root, "config", "set", f"{GATE}.failing_pattern", r"^(FAIL \S+)$")
    ok(root, "decision", "answer", asked[0]["id"], "--option", "fixed")
    assert open_decisions(root) == []
    assert offered(root) == "merge"

    resumed = start(root)
    assert (resumed["action"], resumed["job"]) == ("merge", landing["job"])
    ok(root, "job", "resume", resumed["job"])
    lander = Landing.open(root)
    closed_with_test(lander.claims)
    lander.run(resumed["job"])
    assert job_of(root, landing["job"])["state"] == "succeeded"
    assert json.loads(ok(root, "task", "get", NODE, "--json").stdout)["status"] == "COMPLETED"
