"""The four flows the merge order changes beyond the container seam, driven through the real CLI on
scratch estates: a task, a plan with review off, a spec with fix off and a sensitive container each
end where the order says, and the target moves only at a merge."""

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
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.merge import MergeJobs

runner = CliRunner()
AGENT = ("--agent", "agent-a")
# Each spec is the root of one flow, built once and copied per test.
TASK_SPEC = "T1"
UNREVIEWED_PLAN_SPEC = "U1"
FIXLESS_SPEC = "F1"
SENSITIVE_SPEC = "X1"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout.strip()


def add_chain(
    root: Path, spec: str, *, spec_flags: tuple[str, ...], plan_flags: tuple[str, ...]
) -> str:
    """`spec` over one plan over one task, which declares `a.py`; returns the task's id."""
    ok(root, "spec", "add", spec, "--slug", spec, *spec_flags)
    plan = f"{spec}-P"
    ok(root, "plan", "add", "P", "--spec", spec, "--slug", "P", *plan_flags)
    return plan


def add_task(root: Path, plan: str, *flags: str) -> str:
    ok(
        root,
        *("task", "add", "t", "--plan", plan, "--slug", "t", "--repo", "core"),
        *("--set", 'declared_files=["a.py"]', *flags),
    )
    node = f"{plan}-t"
    prove_estate(root, node)
    return node


def build(root: Path) -> None:
    add_task(
        root,
        add_chain(
            root, TASK_SPEC, spec_flags=("--no-review", "--no-fix"), plan_flags=("--no-review",)
        ),
        "--review",
        "--fix",
    )
    add_task(
        root,
        add_chain(
            root,
            UNREVIEWED_PLAN_SPEC,
            spec_flags=("--no-review", "--no-fix"),
            plan_flags=("--no-review",),
        ),
        "--no-review",
        "--no-fix",
    )
    add_task(
        root,
        add_chain(
            root, FIXLESS_SPEC, spec_flags=("--review", "--fix"), plan_flags=("--no-review",)
        ),
        "--no-review",
        "--no-fix",
    )
    add_task(
        root,
        add_chain(
            root, SENSITIVE_SPEC, spec_flags=("--review", "--fix"), plan_flags=("--no-review",)
        ),
        "--no-review",
        "--no-fix",
        "--set",
        "sensitive=migration",
    )


def without_fix(root: Path, node_id: str) -> None:
    """The store holds `node_id` with fix off, a state the CLI refuses to write for a spec that
    reviews with no parent above it."""
    db = DatabaseManager(root / ".taskmanager")
    try:
        nodes = NodeRepository(db)
        node = nodes.get_node(node_id)
        assert node is not None
        nodes.save_node(node.model_copy(update={"fix": False}), keep_cycle=True)
    finally:
        db.close()


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; `merge` runs the job in this one.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    return copied("merge-flows", build, tmp_path / "estate")


def node_of(root: Path, node: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", node, "--json").stdout)
    return doc


def start(root: Path, node: str, action: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", node, *AGENT, "--session", "sess-1").stdout
    )
    assert step["action"] == action, step
    return step


def commit_in(worktree: Path, content: str) -> str:
    (worktree / "a.py").write_text(content)
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "work")
    return git(worktree, "rev-parse", "HEAD")


def implement(root: Path, node: str) -> None:
    step = start(root, node, "implement")
    commit_in(Path(step["worktree"]), "v1\n")
    ok(root, "task", "complete", node)


def fix(root: Path, node: str) -> None:
    """Claims `node`'s fix, answers every open finding and closes the step."""
    step = start(root, node, "fix")
    worktree = Path(step["worktrees"]["core"])
    sha = commit_in(worktree, "v2\n")
    for finding in json.loads(ok(root, "finding", "list", node, "--open", "--json").stdout):
        ok(root, "finding", "close", node, str(finding["number"]), "--commit", sha)
    ok(root, "task", "complete", node)


def merge(root: Path, node: str) -> None:
    step = start(root, node, "merge")
    merger = MergeJobs.open(root)
    closed_with_test(merger.claims)
    merger.run(step["job"])
    state = json.loads(ok(root, "job", "status", step["job"]).stdout)["state"]
    assert state == "succeeded", state


def review(root: Path, node: str, *verdict: str, finding: tuple[str, ...] = ()) -> None:
    start(root, node, "review")
    if finding:
        ok(root, "finding", "add", node, "--at", "a.py:1", "--breaks", "wrong", *finding)
    ok(root, "task", "review", node, *verdict)


def target_tip(root: Path) -> str:
    return git(root / "core", "rev-parse", "main")


def status(root: Path, node: str) -> tuple[str, str | None]:
    doc = node_of(root, node)
    return str(doc["status"]), doc["next_action"]


def finish_children(root: Path, spec: str) -> None:
    """The spec's task implemented and its plan merged: the spec is at the end of its children."""
    implement(root, f"{spec}-P-t")
    merge(root, f"{spec}-P-t")
    assert status(root, f"{spec}-P")[0] == "IMPLEMENTED"
    merge(root, f"{spec}-P")


def test_a_reviewed_task_merges_after_its_review_and_fixes_its_minors_after_its_merge(
    root: Path,
) -> None:
    node = f"{TASK_SPEC}-P-t"
    implement(root, node)
    assert status(root, node) == ("IMPLEMENTED", "review")

    review(root, node, "--approve", finding=("--minor",))
    assert status(root, node) == ("REVIEWED", "merge")
    assert "a.py" not in git(root / "core", "ls-tree", "--name-only", f"tm/{TASK_SPEC}-P").split()

    merge(root, node)
    assert git(root / "core", "show", f"tm/{TASK_SPEC}-P:a.py") == "v1"
    assert status(root, node) == ("REVIEWED", "fix")

    fix(root, node)
    assert status(root, node) == ("FIXED", "merge")
    merge(root, node)
    assert status(root, node) == ("DONE", None)
    assert git(root / "core", "show", f"tm/{TASK_SPEC}-P:a.py") == "v2"


def test_a_plan_with_review_off_merges_once_its_tasks_are_merged_and_is_done(root: Path) -> None:
    node = f"{UNREVIEWED_PLAN_SPEC}-P-t"
    plan = f"{UNREVIEWED_PLAN_SPEC}-P"
    implement(root, node)
    merge(root, node)

    assert status(root, plan) == ("IMPLEMENTED", "merge")
    merge(root, plan)

    assert status(root, plan) == ("DONE", None)
    assert git(root / "core", "show", f"tm/{UNREVIEWED_PLAN_SPEC}:a.py") == "v1"


def test_a_spec_with_fix_off_whose_review_rejects_fails_with_its_target_unmoved(
    root: Path,
) -> None:
    before = target_tip(root)
    without_fix(root, FIXLESS_SPEC)
    finish_children(root, FIXLESS_SPEC)
    assert status(root, FIXLESS_SPEC) == ("IMPLEMENTED", "review")

    review(root, FIXLESS_SPEC, "--reject", finding=("--blocking",))

    assert status(root, FIXLESS_SPEC) == ("FAILED", None)
    assert target_tip(root) == before
    assert "a.py" not in git(root / "core", "ls-tree", "--name-only", "main").split()


def test_a_sensitive_container_s_fix_is_reviewed_again_before_its_merge(root: Path) -> None:
    before = target_tip(root)
    finish_children(root, SENSITIVE_SPEC)
    review(root, SENSITIVE_SPEC, "--reject", finding=("--blocking",))
    assert status(root, SENSITIVE_SPEC) == ("REVIEWED", "fix")
    fix(root, SENSITIVE_SPEC)

    assert status(root, SENSITIVE_SPEC) == ("FIXED", "review")
    assert target_tip(root) == before

    review(root, SENSITIVE_SPEC, "--approve", "--clean")
    assert status(root, SENSITIVE_SPEC) == ("REVIEWED", "merge")
    assert target_tip(root) == before

    merge(root, SENSITIVE_SPEC)
    assert status(root, SENSITIVE_SPEC) == ("DONE", None)
    assert git(root / "core", "show", "main:a.py") == "v2"
