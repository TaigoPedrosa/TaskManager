"""A sensitive container whose target moved twice, driven through the real CLI on a scratch estate:
the claim syncs the target into `tm/<spec>` and an agent resolves the conflict there, the review
rejects and the fix is reviewed again, the target moves cleanly and the merge claim syncs with no
agent, and the one merge ends the spec at DONE having read what the review read."""

import json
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

runner = CliRunner()
AGENT = ("--agent", "agent-a")
SPEC = "C1"
PLAN = f"{SPEC}-P"
TASK = f"{PLAN}-t"
FAILING_PATTERN = r"^(FAIL \S+)$"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def build(root: Path) -> None:
    for gate in ("main", "parent"):
        ok(root, "config", "set", f"repos.core.gates.{gate}.command", f'echo {gate} >> "$GATE_LOG"')
        ok(root, "config", "set", f"repos.core.gates.{gate}.failing_pattern", FAILING_PATTERN)
    ok(root, "spec", "add", SPEC, "--slug", SPEC, "--review", "--fix")
    ok(root, "plan", "add", "P", "--spec", SPEC, "--slug", "P", "--no-review")
    ok(
        root,
        *("task", "add", "t", "--plan", PLAN, "--slug", "t", "--repo", "core"),
        *("--set", 'declared_files=["a.py"]', "--no-review", "--no-fix"),
        *("--set", "sensitive=migration"),
    )
    ok(
        root,
        *("verify", "add", SPEC, "-t", "test_command", "--target", "spec-row"),
        *("--pattern", 'echo ran >> "$ROW_LOG"'),
    )
    prove_estate(root)


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; `run` in this one stands in for it.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    monkeypatch.setenv("GATE_LOG", str(tmp_path / "gate.log"))
    monkeypatch.setenv("ROW_LOG", str(tmp_path / "row.log"))
    return copied("merge-container-flow", build, tmp_path / "estate")


def runs(root: Path, name: str) -> list[str]:
    log = root.parent / name
    return log.read_text().split() if log.exists() else []


def start(root: Path, node: str, action: str) -> dict[str, Any]:
    res = tm(root, "task", "start", node, *AGENT, "--session", "sess-1")
    assert res.exit_code == (3 if action == "blocked" else 0), res.output
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    assert step["action"] == action, step
    return step


def commit_in(worktree: Path, content: str) -> str:
    (worktree / "a.py").write_text(content)
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "work")
    return git(worktree, "rev-parse", "HEAD")


def run_job(root: Path, job: str) -> str:
    merger = MergeJobs.open(root)
    closed_with_test(merger.claims)
    merger.run(job)
    state: str = json.loads(ok(root, "job", "status", job).stdout)["state"]
    return state


def merge(root: Path, node: str) -> str:
    step = start(root, node, "merge")
    state = run_job(root, step["job"])
    assert state == "succeeded", ok(root, "job", "status", step["job"]).stdout
    job: str = step["job"]
    return job


def move_main(root: Path, content: str, name: str) -> str:
    """One commit on `main` of the target repository, as another node's merge leaves it."""
    core = root / "core"
    scratch = root.parent / f"scratch-{name}"
    git(core, "worktree", "add", "-q", "--detach", str(scratch), "main")
    (scratch / name).write_text(content)
    git(scratch, "add", name)
    git(scratch, "commit", "-q", "-m", f"main: {name}")
    sha = git(scratch, "rev-parse", "HEAD")
    git(core, "worktree", "remove", "--force", str(scratch))
    git(core, "merge", "-q", "--ff-only", sha)
    return sha


def jobs_of(root: Path, node: str) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = json.loads(ok(root, "job", "list", "--json").stdout)
    return [j for j in jobs if j["node_id"] == node]


def test_a_container_whose_target_moved_is_synced_reviewed_fixed_and_merged_once(
    root: Path,
) -> None:
    step = start(root, TASK, "implement")
    commit_in(Path(step["worktree"]), "v1\n")
    ok(root, "task", "complete", TASK)
    merge(root, TASK)
    merge(root, PLAN)
    assert json.loads(ok(root, "task", "get", SPEC, "--json").stdout)["next_action"] == "review"
    descendants = runs(root, "gate.log")
    move_main(root, "main\n", "a.py")

    held = start(root, SPEC, "blocked")
    assert run_job(root, held["job"]) == "needs_agent"
    handed = start(root, SPEC, "sync")
    assert handed["job"] == held["job"] and handed["branch"] == f"tm/{SPEC}"
    worktree = Path(handed["worktree"])
    (worktree / "a.py").write_text("both\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "--no-edit")
    ok(root, "job", "resume", held["job"], *AGENT, "--token", handed["token"])
    assert run_job(root, held["job"]) == "succeeded"
    assert git(root / "core", "show", f"tm/{SPEC}:a.py") == "both"
    assert runs(root, "gate.log") == descendants

    review = start(root, SPEC, "review")
    assert review["branch"] == f"tm/{SPEC}"
    ok(root, "finding", "add", SPEC, "--at", "a.py:1", "--breaks", "wrong", "--blocking")
    ok(root, "task", "review", SPEC, "--reject")
    fix = start(root, SPEC, "fix")
    sha = commit_in(Path(fix["worktrees"]["core"]), "v2\n")
    for finding in json.loads(ok(root, "finding", "list", SPEC, "--open", "--json").stdout):
        ok(root, "finding", "close", SPEC, str(finding["number"]), "--commit", sha)
    ok(root, "task", "complete", SPEC)
    start(root, SPEC, "review")
    reviewed = git(root / "core", "diff", f"main...tm/{SPEC}")
    ok(root, "task", "review", SPEC, "--approve", "--clean")

    before = move_main(root, "moved\n", "z.py")
    held = start(root, SPEC, "blocked")
    assert run_job(root, held["job"]) == "succeeded"
    assert len([j for j in jobs_of(root, SPEC) if j["kind"] == "sync"]) == 2
    assert runs(root, "gate.log") == descendants
    assert git(root / "core", "diff", f"main...tm/{SPEC}") == reviewed
    job = merge(root, SPEC)

    squash = git(root / "core", "rev-parse", "main")
    assert git(root / "core", "rev-parse", f"{squash}^") == before
    assert "a.py" in reviewed
    assert git(root / "core", "diff", f"{squash}^", squash) == reviewed
    assert json.loads(ok(root, "task", "get", SPEC, "--json").stdout)["status"] == "DONE"
    assert runs(root, "row.log") == ["ran"]
    assert runs(root, "gate.log") == [*descendants, "main"]
    merges = [j for j in jobs_of(root, SPEC) if j["kind"] == "merge"]
    assert [(j["id"], j["state"]) for j in merges] == [(job, "succeeded")]
