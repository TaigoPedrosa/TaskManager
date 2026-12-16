"""Three tasks of one plan that share a class run side by side, a changed line under a shared key
is refused at close, and the plan branch's gate passes, through the real CLI on one estate."""

import json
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
from taskmanager.engine.merge import MergeJobs

runner = CliRunner()
AGENT = ("--agent", "agent-a")
PLAN = "S1-P1"
T1, T2, T3, T4 = (f"{PLAN}-t{n}" for n in (1, 2, 3, 4))
SOURCE = "a.py"
SOURCE_TEXT = """class Config:
    def load(self):
        return 1
"""
CHECKS = {
    T1: "retries = 3",
    T2: "timeout = 5",
    T3: "def load_all",
    T4: "class Config(object)",
}


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def add_task(root: Path, slug: str, declared: list[str], shared: list[str]) -> None:
    ok(
        root,
        *(
            "task",
            "add",
            slug,
            "--plan",
            PLAN,
            "--slug",
            slug,
            "--repo",
            "core",
            "--no-review",
            "--no-fix",
        ),
        *("--set", f"declared_files={json.dumps(declared)}"),
        *("--set", f"shared_files={json.dumps(shared)}"),
    )
    node = f"{PLAN}-{slug}"
    check = ("--type", "file_contains", "--target", SOURCE, "--pattern", CHECKS[node])
    ok(root, "verify", "add", node, *check)
    assert tm(root, "verify", "run", node, "--ref", "main").exit_code == 1


def build(root: Path) -> None:
    core = root / "core"
    (core / SOURCE).write_text(SOURCE_TEXT)
    git(core, "add", "-A")
    git(core, "commit", "-q", "-m", "seed a")
    for step in ("one", "two"):
        git(core, "commit", "-q", "--allow-empty", "-m", step)
    git(core, "push", "-q", "origin", "HEAD:main")
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    shared = [f"{SOURCE}::Config"]
    add_task(root, "t1", [f"{SOURCE}::Config.retries"], shared)
    add_task(root, "t2", [f"{SOURCE}::Config.timeout"], shared)
    add_task(root, "t3", [f"{SOURCE}::Config.load_all"], shared)
    add_task(root, "t4", [f"{SOURCE}::Config"], [])


@pytest.fixture(scope="module", name="root")
def root_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return copied("lock-scope-seam", build, tmp_path_factory.mktemp("seam") / "estate")


@pytest.fixture(autouse=True)
def runner_in_process(monkeypatch: pytest.MonkeyPatch) -> None:
    # A merge claim spawns its own runner process; `land` runs the job in this one.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)


def start(root: Path, node: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", node, *AGENT, "--session", "sess-1").stdout
    )
    return step


def write(worktree: Path, text: str) -> None:
    (worktree / SOURCE).write_text(text)
    git(worktree, "add", SOURCE)
    git(worktree, "commit", "-q", "-m", "change a")


def get(root: Path, node: str) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(ok(root, "task", "get", node, "--json").stdout)
    return out


def test_discovery_chooses_the_three_sharing_tasks_and_holds_the_one_taking_the_class(
    root: Path,
) -> None:
    payload = json.loads(ok(root, "wave", "discover", "--session", "s").stdout.splitlines()[0])

    assert {entry["id"] for entry in payload["chosen"]} == {T1, T2, T3}
    assert f"{T4}: declared_files overlap {T1}, {T2}, {T3}" in payload["held"]


def test_two_sharing_tasks_start_and_their_rows_are_shared_in_the_plan_domain(root: Path) -> None:
    for node in (T1, T2):
        assert start(root, node)["action"] == "implement"

    rows = json.loads(ok(root, "run", "list", "--json").stdout)["locks"]

    held = {(r["task_id"], r["scope"], r["lock_type"], r["domain"]) for r in rows}
    assert {(T1, "::Config", "shared", PLAN), (T2, "::Config", "shared", PLAN)} <= held
    assert {(T2, "::Config.timeout", "exclusive", PLAN)} <= held


def test_a_task_adding_its_field_closes(root: Path) -> None:
    step = get(root, T2)["lease"]
    worktree = Path(step["worktree_path"])
    write(worktree, SOURCE_TEXT.replace("class Config:\n", "class Config:\n    timeout = 5\n\n"))
    ok(root, "verify", "run", T2, "--ref", f"tm/{T2}")

    ok(root, "task", "complete", T2, *AGENT, "--token", step["token"])

    assert get(root, T2)["status"] == "IMPLEMENTED"


def test_a_task_changing_a_line_inside_the_shared_class_is_refused_naming_tm_task_declare(
    root: Path,
) -> None:
    step = get(root, T1)["lease"]
    worktree = Path(step["worktree_path"])
    changed = SOURCE_TEXT.replace("class Config:\n", "class Config:\n    retries = 3\n\n")
    write(worktree, changed.replace("return 1", "return 2"))
    ok(root, "verify", "run", T1, "--ref", f"tm/{T1}")

    res = tm(root, "task", "complete", T1, *AGENT, "--token", step["token"])

    message = " ".join(res.output.split())
    assert res.exit_code == 1
    assert f"{T1}'s branch changes {SOURCE} lines" in message
    assert f"`tm task declare {T1} --add {SOURCE}::Config.load`" in message
    assert get(root, T1)["status"] == "IMPLEMENTING"


def test_the_held_task_lists_its_exclusive_lock_and_domain(root: Path) -> None:
    got = get(root, T4)

    assert {"key": f"core:{SOURCE}::Config", "mode": "exclusive"} in got["locks"]
    assert got["lock_domain"] == PLAN


def test_the_plan_branch_gate_passes_after_the_closed_task_lands(root: Path) -> None:
    step = start(root, T2)
    assert step["action"] == "merge"
    landing = MergeJobs.open(root)
    closed_with_test(landing.claims)
    landing.run(step["job"])

    ok(root, "gate", "run", "core", "--spec", "S1", "--ref", f"tm/{PLAN}")
