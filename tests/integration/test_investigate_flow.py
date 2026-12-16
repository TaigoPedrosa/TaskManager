"""A node that reaches FAILED by each way in is investigated once, through the real CLI on a scratch
estate, and the second failure reaches its owner."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from support.closing import closed_with_test
from support.owned import owned_args
from support.proofs import prove_estate
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.merge import MergeJobs

runner = CliRunner()
SPEC = "S1"
PLAN = "S1-P1"
AGENT = ("--agent", "agent-a")
CAUSE = "the verification names a file the branch never gets"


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
    """A spec that neither reviews nor fixes, and a plan under it."""
    ok(root, "spec", "add", "S", "--slug", SPEC, "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", SPEC, "--slug", "P1")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # A merge claim spawns its own runner process; `land` runs the job in this one.
    monkeypatch.setattr(MergeJobs, "_launch", lambda self, job: None)
    return copied("investigate-flow", build, tmp_path / "estate")


def add_task(root: Path, slug: str, *flags: str, check: str = "") -> str:
    """The task, its check proved as a planner leaves it: `check` names the file its
    `file_exists` row reads, else it gets the suite's seeded row."""
    ok(
        root,
        *("task", "add", slug, "--plan", PLAN, "--slug", slug, "--repo", "core"),
        *("--set", 'declared_files=["a.py"]', *flags),
    )
    node = f"{PLAN}-{slug}"
    if check:
        ok(root, "verify", "add", node, "-t", "file_exists", "--target", check)
    prove_estate(root, node)
    return node


def task(root: Path, node: str) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", node, "--json").stdout)
    return doc


def discover(root: Path) -> dict[str, dict[str, Any]]:
    res = ok(
        root,
        *("wave", "discover", "--session", "s"),
    )
    chosen = json.loads(res.stdout.split("\n")[0])["chosen"]
    return {c["id"]: c for c in chosen}


def offered(root: Path, node: str) -> str | None:
    found = discover(root).get(node)
    return None if found is None else str(found["action"])


def start(root: Path, node: str) -> dict[str, Any]:
    res = ok(root, "task", "start", node, *AGENT, "--session", "sess-1")
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return step


def commit(step: dict[str, Any]) -> str:
    worktree = Path(step["worktree"])
    (worktree / "a.py").write_text(f"{step['token']}\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "work")
    return git(worktree, "rev-parse", "HEAD")


def implement(root: Path, node: str) -> None:
    assert start(root, node)["action"] == "implement"
    # The commit is the claim's own worktree head: the step closes on it.
    ok(root, "task", "complete", node)


def work(root: Path, node: str, action: str) -> None:
    """Claims `node`'s implement or fix step, commits, answers every open finding and closes it."""
    step = start(root, node)
    assert step["action"] == action
    sha = commit(step)
    if action == "fix":
        for finding in json.loads(ok(root, "finding", "list", node, "--open", "--json").stdout):
            ok(root, "finding", "close", node, str(finding["number"]), "--commit", sha)
    ok(root, "task", "complete", node)


def land(root: Path, node: str) -> None:
    step = start(root, node)
    assert step["action"] == "merge"
    landing = MergeJobs.open(root)
    closed_with_test(landing.claims)
    landing.run(step["job"])
    res = ok(root, "job", "status", step["job"])
    assert json.loads(res.stdout)["state"] != "running"


def reject(root: Path, node: str, *, reopen: bool = False) -> None:
    """Claims `node`'s review and rejects it, over a finding it adds or reopens."""
    assert start(root, node)["action"] == "review"
    if reopen:
        ok(root, "finding", "reopen", node, "1")
    else:
        ok(root, "finding", "add", node, "--at", "a.py:1", "--breaks", "wrong", "--blocking")
    ok(root, "task", "review", node, "--reject")


def stall(root: Path, node: str, times: int) -> None:
    """Claims `node`'s step and releases it bare `times` times: one step failure each."""
    for _ in range(times):
        assert start(root, node)["action"] in {"implement", "fix", "merge"}
        ok(root, "task", "release", node)


def investigate(root: Path, node: str, back_to: str, *, note: str = CAUSE) -> None:
    """The investigation of `node`: offered on the strong route, claimed, recorded and closed, and
    discovery then offers `back_to`."""
    found = discover(root)[node]
    assert (found["action"], found["route"]) == ("investigate", "strong")
    step = start(root, node)
    assert (step["action"], step["route"], step["worktree"]) == ("investigate", "strong", None)
    held = (*AGENT, "--token", step["token"])
    ok(root, "note", "add", node, note, *held)
    spent = task(root, node)["investigations"]
    context = f"the file exists on the branch, as investigation {spent} found"
    ok(root, "section", "set", f"{node}:context", "--content", context)
    ok(root, "task", "complete", node, *held)
    doc = task(root, node)
    assert (doc["resume_at"], doc["lease"]) == (None, None)
    assert offered(root, node) == back_to


def failed_decisions(root: Path, node: str) -> list[dict[str, str]]:
    """The open failed decisions on `node`, each with its id and the context it carries."""
    listed = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    title = f"{node} failed: investigate, or reopen with your own answer?"
    return [
        {"id": d["id"], "context": ok(root, "section", "get", f"{d['id']}:context").stdout}
        for d in listed
        if d["title"] == title
    ]


def open_questions(root: Path) -> list[str]:
    listed = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    return [str(d["title"]) for d in listed]


def reaches_the_owner(root: Path, node: str, *, investigated: int) -> dict[str, str]:
    """`node` failed with no investigation left: one failed decision holds it and discovery offers
    nothing on it."""
    doc = task(root, node)
    assert (doc["status"], doc["next_action"], doc["resume_at"]) == ("FAILED", None, None)
    assert doc["investigations"] == investigated
    decisions = failed_decisions(root, node)
    assert len(decisions) == 1, open_questions(root)
    assert offered(root, node) is None
    return decisions[0]


def test_a_landing_failing_its_attempts_is_investigated_and_resumes_at_the_fix(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_merge_attempts", "1")
    node = add_task(root, "t", "--review", "--fix", check="nope.py")
    implement(root, node)
    assert start(root, node)["action"] == "review"
    ok(root, "task", "review", node, "--approve", "--clean")
    land(root, node)
    assert task(root, node)["next_action"] == "fix"
    work(root, node, "fix")
    land(root, node)
    doc = task(root, node)
    assert (doc["status"], doc["resume_at"], doc["investigations"]) == ("FAILED", "REVIEWED", 0)
    assert failed_decisions(root, node) == []

    investigate(root, node, "fix", note=CAUSE)
    assert task(root, node)["investigations"] == 1


def test_a_sensitive_fix_rejected_by_its_review_is_investigated_then_fails_to_the_owner(
    root: Path,
) -> None:
    node = add_task(root, "s", "--review", "--fix", "--set", "sensitive=migration")
    implement(root, node)
    reject(root, node)
    work(root, node, "fix")
    reject(root, node, reopen=True)
    doc = task(root, node)
    assert (doc["status"], doc["resume_at"], doc["investigations"]) == ("FAILED", "REVIEWED", 0)
    assert failed_decisions(root, node) == []

    investigate(root, node, "fix")
    work(root, node, "fix")
    reject(root, node, reopen=True)

    decision = reaches_the_owner(root, node, investigated=1)
    assert CAUSE in decision["context"]


def test_a_step_released_max_step_failures_times_is_investigated_then_fails_to_the_owner(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_step_failures", "2")
    node = add_task(root, "r", "--no-review", "--no-fix")
    stall(root, node, 1)
    assert task(root, node)["status"] == "READY"
    assert offered(root, node) == "implement"
    stall(root, node, 1)
    doc = task(root, node)
    assert (doc["status"], doc["resume_at"], doc["step_failures"]) == ("FAILED", "READY", 2)
    assert failed_decisions(root, node) == []

    investigate(root, node, "implement")
    assert task(root, node)["step_failures"] == 0
    stall(root, node, 2)

    decision = reaches_the_owner(root, node, investigated=1)
    assert CAUSE in decision["context"]
    assert "Already investigated" in decision["context"]


def test_an_investigation_released_bare_opens_the_failed_decision(root: Path) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    node = add_task(root, "b", "--no-review", "--no-fix")
    stall(root, node, 1)
    step = start(root, node)
    assert step["action"] == "investigate"

    ok(root, "task", "release", node, *AGENT, "--token", step["token"])

    decision = reaches_the_owner(root, node, investigated=1)
    assert "its investigation ended without closing" in decision["context"]


def test_an_investigation_handed_back_with_a_decision_leaves_only_its_own_question(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    node = add_task(root, "h", "--no-review", "--no-fix")
    stall(root, node, 1)
    step = start(root, node)
    question = "drop the acceptance line the fix cannot meet?"

    ok(
        root,
        *("task", "release", node, "--blocked", "--decision", question),
        *("--option", "drop|Drop it|the owner rules|none", "--option", "keep|Keep it|as is|none"),
        *("--recommend", "keep", *AGENT, "--token", step["token"]),
    )

    assert open_questions(root) == [question]
    assert task(root, node)["next_action"] is None
    assert offered(root, node) is None


def test_a_reviewed_fix_off_container_rejected_below_a_reviewed_parent_merges_asking_no_one(
    root: Path,
) -> None:
    ok(root, "spec", "add", "R", "--slug", "R1", "--review", "--fix")
    fix_off = ("--review", "--no-fix", "--merge", "parent")
    ok(root, "plan", "add", "Q", "--spec", "R1", "--slug", "Q1", *fix_off)
    child = "R1-Q1-q"
    ok(root, "task", "add", "q", "--plan", "R1-Q1", "--slug", "q", "--repo", "core")
    prove_estate(root, child)
    implement(root, child)
    land(root, child)
    assert task(root, "R1-Q1")["status"] == "IMPLEMENTED"

    reject(root, "R1-Q1")

    doc = task(root, "R1-Q1")
    assert (doc["status"], doc["resume_at"], doc["investigations"]) == ("REVIEWED", None, 0)
    assert doc["next_action"] == "merge"
    assert failed_decisions(root, "R1-Q1") == []


def test_a_fix_off_nodes_failed_landing_is_investigated_and_resumes_at_the_fix(
    root: Path,
) -> None:
    node = add_task(root, "o", "--no-review", "--no-fix", check="nope.py")
    implement(root, node)
    land(root, node)

    assert task(root, node)["resume_at"] == "REVIEWED"
    investigate(root, node, "fix")


def test_completing_an_investigation_as_superseded_replaces_the_node_with_its_new_task(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    node = add_task(root, "x", "--no-review", "--no-fix")
    stall(root, node, 1)
    step = start(root, node)
    replacement = add_task(root, "y", "--no-review", "--no-fix")

    closed = ok(
        root,
        *("task", "complete", node, "--superseded-by", replacement),
        *(*AGENT, "--token", step["token"]),
    )

    doc = task(root, node)
    assert doc["superseded_by"]["id"] == replacement
    assert doc["status"] == "SUPERSEDED"
    assert f"{node} is SUPERSEDED" in closed.stdout
    assert offered(root, node) is None
    assert offered(root, replacement) == "implement"
    assert failed_decisions(root, node) == []


def test_the_owners_reopen_answer_on_an_investigated_node_reopens_it_and_its_next_failure_asks_again(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    node = add_task(root, "w", "--no-review", "--no-fix")
    stall(root, node, 1)
    investigate(root, node, "implement")
    stall(root, node, 1)
    first = reaches_the_owner(root, node, investigated=1)

    ok(root, "decision", "answer", first["id"], "--custom", "retry it")

    assert (task(root, node)["status"], task(root, node)["investigations"]) == ("READY", 1)
    assert offered(root, node) == "implement"
    stall(root, node, 1)
    second = reaches_the_owner(root, node, investigated=1)
    assert second["id"] != first["id"]


def test_max_investigations_zero_asks_the_owner_at_the_first_failure(root: Path) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    ok(root, "config", "set", "max_investigations", "0")
    node = add_task(root, "z", "--no-review", "--no-fix")

    stall(root, node, 1)

    reaches_the_owner(root, node, investigated=0)


def test_max_investigations_two_investigates_a_node_twice_before_asking_its_owner(
    root: Path,
) -> None:
    ok(root, "config", "set", "max_step_failures", "1")
    ok(root, "config", "set", "max_investigations", "2")
    node = add_task(root, "k", "--no-review", "--no-fix")

    stall(root, node, 1)
    investigate(root, node, "implement")
    stall(root, node, 1)
    assert failed_decisions(root, node) == []
    investigate(root, node, "implement")
    stall(root, node, 1)

    reaches_the_owner(root, node, investigated=2)
