"""`tm task complete` of an implement or a container's fix reads the branch's diff against the
node's keys and modes, through the real CLI on one estate: a field added under a shared class
closes, a changed line under a shared key, a container fix outside its lock set and a Python file
that does not parse are refused with nothing changed."""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from support.closing import closed_with_test
from support.owned import owned_args
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.landing import Landing

runner = CliRunner()
AGENT = ("--agent", "agent-a")
CONF = "src/conf.py"
CONF_TEXT = """class Config:
    retries = 3

    def load(self):
        return self.retries


def other():
    return 1
"""
BROKEN = "src/broken.py"
BROKEN_TEXT = "def f():\n    return 1\n"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def add_task(root: Path, plan: str, slug: str, declared: list[str], shared: list[str]) -> str:
    ok(
        root,
        *("task", "add", slug, "--plan", plan, "--slug", slug, "--repo", "core"),
        *("--set", f"declared_files={json.dumps(declared)}"),
        *("--set", f"shared_files={json.dumps(shared)}"),
    )
    return f"{plan}-{slug}"


def build(root: Path) -> None:
    core = root / "core"
    for name, text in ((CONF, CONF_TEXT), (BROKEN, BROKEN_TEXT)):
        (core / name).parent.mkdir(parents=True, exist_ok=True)
        (core / name).write_text(text)
    git(core, "add", "-A")
    git(core, "commit", "-q", "-m", "seed")
    git(core, "push", "-q", "origin", "HEAD:main")
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    add_task(root, "S1-P1", "field", [f"{CONF}::Config.timeout"], [f"{CONF}::Config"])
    add_task(root, "S1-P1", "edit", [f"{CONF}::other"], [f"{CONF}::Config"])
    add_task(root, "S1-P1", "broken", [f"{BROKEN}::f"], [])
    ok(root, "plan", "add", "Q", "--spec", "S1", "--slug", "P2", "--review", "--fix")
    add_task(root, "S1-P2", "inner", [f"{CONF}::Config.load"], [])
    ok(root, "plan", "add", "R", "--spec", "S1", "--slug", "P3", "--review", "--fix")
    add_task(root, "S1-P3", "inner", [f"{CONF}::Config.load"], [])
    ok(root, "task", "update", "S1-P3", "--set", 'declared_files=["notes.txt"]')


@pytest.fixture(scope="module", name="root")
def root_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copied("close-scope", build, tmp_path_factory.mktemp("scope") / "estate")


@pytest.fixture(autouse=True)
def runner_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    # A merge claim spawns its own runner process; `land` runs the job in this one.
    monkeypatch.setattr(Landing, "_launch", lambda self, job: None)


def start(root: Path, node: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", node, *AGENT, "--session", "sess-1").stdout
    )
    return step


def write(worktree: Path, path: str, text: str) -> None:
    (worktree / path).write_text(text)
    git(worktree, "add", path)
    git(worktree, "commit", "-q", "-m", f"change {path}")


def close(root: Path, node: str, step: dict[str, Any]) -> Result:
    return tm(root, "task", "complete", node, *AGENT, "--token", step["token"])


def refused(root: Path, node: str, step: dict[str, Any]) -> str:
    res = close(root, node, step)
    assert res.exit_code == 1, res.output
    assert json.loads(ok(root, "task", "get", node, "--json").stdout)["status"] == step_status(step)
    return " ".join(res.output.split())


def step_status(step: dict[str, Any]) -> str:
    return {"implement": "IMPLEMENTING", "fix": "FIXING"}[step["action"]]


def test_a_task_adding_a_field_under_a_shared_class_closes(root: Path) -> None:
    node = "S1-P1-field"
    step = start(root, node)
    assert step["action"] == "implement"
    write(
        Path(step["worktree"]),
        CONF,
        CONF_TEXT.replace("    retries = 3\n", "    retries = 3\n    timeout = 5\n"),
    )
    ok(root, "verify", "run", node, "--ref", f"tm/{node}")

    ok(root, "task", "complete", node, *AGENT, "--token", step["token"])

    assert json.loads(ok(root, "task", "get", node, "--json").stdout)["status"] == "IMPLEMENTED"


def test_a_task_changing_a_line_under_a_shared_key_is_refused_naming_the_scope(root: Path) -> None:
    node = "S1-P1-edit"
    step = start(root, node)
    write(Path(step["worktree"]), CONF, CONF_TEXT.replace("retries = 3", "retries = 4"))

    message = refused(root, node, step)

    assert (
        f"{node}'s branch changes {CONF} lines 2-2 in ::Config.retries outside its exclusive "
        f"keys: declare it with `tm task declare {node} --add {CONF}::Config.retries`, or "
        "remove the change"
    ) in message


def test_a_python_file_that_does_not_parse_is_refused_with_its_parse_error(root: Path) -> None:
    node = "S1-P1-broken"
    step = start(root, node)
    write(Path(step["worktree"]), BROKEN, "def f(:\n    return 1\n")

    message = refused(root, node, step)

    assert f"{node}'s branch changes {BROKEN}, which does not parse (" in message
    assert f"`tm task declare {node} --add {BROKEN}`" in message


def land(root: Path, node: str) -> None:
    step = start(root, node)
    assert step["action"] == "merge"
    landing = Landing.open(root)
    closed_with_test(landing.claims)
    landing.run(step["job"])


def rejected_plan_fix(root: Path, plan: str) -> dict[str, Any]:
    inner = f"{plan}-inner"
    step = start(root, inner)
    # The core repository outlives a test, so each plan writes numbers no earlier one did.
    mark = ord(plan[-1])
    worktree = Path(step["worktree"])
    write(
        worktree,
        CONF,
        re.sub(
            r"return self.retries.*", f"return self.retries + {mark}", (worktree / CONF).read_text()
        ),
    )
    ok(root, "verify", "run", inner, "--ref", f"tm/{inner}")
    ok(root, "task", "complete", inner, *AGENT, "--token", step["token"])
    land(root, inner)
    land(root, plan)
    assert start(root, plan)["action"] == "review"
    ok(root, "finding", "add", plan, "--at", f"{CONF}:Config", "--breaks", "wrong", "--blocking")
    ok(root, "task", "review", plan, "--reject")
    fix = start(root, plan)
    assert fix["action"] == "fix"
    worktree = Path(fix["worktree"]) / "core"
    changed = re.sub(r"retries = \d+", f"retries = {100 + mark}", (worktree / CONF).read_text())
    write(worktree, CONF, changed)
    ok(root, "finding", "close", plan, "1", "--commit", git(worktree, "rev-parse", "HEAD"))
    return fix


def test_a_container_fix_changing_a_line_outside_its_lock_set_is_refused(root: Path) -> None:
    plan = "S1-P2"
    fix = rejected_plan_fix(root, plan)

    message = refused(root, plan, fix)

    assert f"{plan}'s branch changes {CONF} lines 2-2 in ::Config.retries" in message


def test_a_container_that_declares_a_key_still_has_its_children_s_keys_checked(root: Path) -> None:
    plan = "S1-P3"
    fix = rejected_plan_fix(root, plan)

    message = refused(root, plan, fix)

    assert f"{plan}'s branch changes {CONF} lines 2-2 in ::Config.retries" in message
