"""The lifecycle verbs of the CLI: claiming the next step, closing it, repair verbs,
conditions, jobs, discovery and the fresh-start archive."""

import json
import sqlite3
import subprocess
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from support.clock import FakeClock
from typer.testing import CliRunner

import taskmanager.cli.main as cli_main
from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import STATE_SCHEMA_VERSION
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp
from taskmanager.di.container import create_container
from taskmanager.engine.discovery import djb2
from taskmanager.engine.operations import Operations
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def build(root: Path) -> None:
    """A spec, a plan and two tasks in the repository `core`; `S1-P1-b` depends on `S1-P1-a`."""
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    tm(root, "task", "add", "b", "--plan", "S1-P1", "--slug", "b", "--depends-on", "S1-P1-a")
    for task in ("S1-P1-a", "S1-P1-b"):
        assert tm(root, "task", "update", task, "--repo", "core").exit_code == 0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("cli-lifecycle", build, tmp_path / "estate")


def get(root: Path, node_id: str) -> dict[str, Any]:
    res = tm(root, "task", "get", node_id, "--json")
    assert res.exit_code == 0, res.output
    doc: dict[str, Any] = json.loads(res.stdout)
    return doc


def start(root: Path, node_id: str, *extra: str) -> tuple[int, dict[str, Any]]:
    res = tm(root, "task", "start", node_id, "--agent", "agent-a", "--session", "sess-1", *extra)
    return res.exit_code, yaml.safe_load(res.stdout)


def approved(root: Path, node_id: str) -> None:
    assert start(root, node_id)[0] == 0
    assert tm(root, "task", "complete", node_id).exit_code == 0
    assert start(root, node_id)[1]["action"] == "review"
    assert tm(root, "task", "review", node_id, "--approve", "--clean").exit_code == 0


def test_a_step_is_claimed_closed_and_released_only_by_the_agent_and_token_that_hold_it(
    root: Path,
) -> None:
    assert [get(root, n)["next_action"] for n in ("S1-P1-a", "S1-P1-b", "S1-P1")] == [
        "implement",
        "implement",
        None,
    ]
    worktrees = (root / "scratch" / "worktrees").resolve()
    code, step = start(root, "S1-P1-a", "--worktree-dir", str(worktrees))
    assert code == 0
    assert set(step) == {
        "action",
        "reason",
        "model",
        "route",
        "job",
        "repos",
        "branch",
        "base",
        "bases",
        "remotes",
        "squashes",
        "sparse",
        "worktree",
        "worktrees",
        "token",
    }
    assert (step["action"], step["repos"], step["branch"], step["base"], step["bases"]) == (
        "implement",
        ["core"],
        "tm/S1-P1-a",
        "tm/S1-P1",
        {"core": "tm/S1-P1"},
    )
    assert Path(step["worktree"]).resolve().is_relative_to(worktrees)
    assert all(Path(p).resolve().is_relative_to(worktrees) for p in step["worktrees"].values())
    assert tm(root, "task", "heartbeat", "S1-P1-a").exit_code == 0
    leases = json.loads(tm(root, "run", "list", "--json").stdout)["leases"]
    assert [(lease["task_id"], lease["action"]) for lease in leases] == [("S1-P1-a", "implement")]
    assert get(root, "S1-P1-a")["next_action"] is None

    for verb in ("complete", "release"):
        assert tm(root, "task", verb, "S1-P1-a", "--agent", "agent-b").exit_code == 1
    wrong = tm(root, "task", "complete", "S1-P1-a", "--token", "not-this-claim")
    assert wrong.exit_code == 1 and "not-this-claim" in wrong.output
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["lease"]["agent_id"], doc["step_failures"]) == (
        "IMPLEMENTING",
        "agent-a",
        0,
    )
    done = tm(root, "task", "complete", "S1-P1-a", "--agent", "agent-a", "--token", step["token"])
    assert done.exit_code == 0
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["state"], doc["phase"], doc["lease"], doc["next_action"]) == (
        "IMPLEMENTED",
        "WAITING_REVIEW",
        "DISPATCHED",
        None,
        "review",
    )

    first = step["token"]
    code, step = start(root, "S1-P1-a")
    assert (code, step["action"]) == (0, "review") and step["token"] != first
    approve = ("task", "review", "S1-P1-a", "--approve", "--clean")
    assert tm(root, *approve, "--agent", "agent-b").exit_code == 1
    assert tm(root, *approve, "--token", first).exit_code == 1
    assert tm(root, "task", "release", "S1-P1-a", "--token", first).exit_code == 1
    assert get(root, "S1-P1-a")["status"] == "REVIEWING"
    assert tm(root, "task", "release", "S1-P1-a", "--token", step["token"]).exit_code == 0
    assert get(root, "S1-P1-a")["status"] == "IMPLEMENTED"

    code, step = start(root, "S1-P1-a")
    assert tm(root, *approve, "--token", step["token"]).exit_code == 0
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["outcome"], doc["verdict"], doc["state"]) == (
        "REVIEWED",
        "approve",
        "nothing open",
        "WAITING_MERGE",
    )


def test_a_blocked_start_exits_3_and_writes_nothing(root: Path) -> None:
    code, step = start(root, "S1-P1-b")
    assert code == 3
    assert step["action"] == "blocked" and step["reason"]
    doc = get(root, "S1-P1-b")
    assert (doc["status"], doc["state"], doc["lease"], doc["blocked_by"]) == (
        "READY",
        "BLOCKED_BY_TASK",
        None,
        ["S1-P1-a"],
    )
    rows = json.loads(tm(root, "task", "list", "--json").stdout)
    assert {r["id"]: (r["status"], r["state"], r["phase"]) for r in rows} == {
        "S1-P1-a": ("READY", "READY", "QUEUED"),
        "S1-P1-b": ("READY", "BLOCKED_BY_TASK", "QUEUED"),
    }


def test_a_review_records_numbered_findings_and_its_fix_answers_each(root: Path) -> None:
    for flags in ([], ["--approve", "--reject"]):
        res = tm(root, "task", "review", "S1-P1-a", *flags)
        assert res.exit_code == 2 and "--approve or --reject" in res.output
    start(root, "S1-P1-a")
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0
    start(root, "S1-P1-a")
    at = ("--at", "core/a.py:read")
    for flags in ([], ["--blocking", "--minor"]):
        res = tm(root, "finding", "add", "S1-P1-a", *at, "--breaks", "x", *flags)
        assert res.exit_code == 2 and "--blocking or --minor" in res.output
    blocking = tm(
        root, "finding", "add", "S1-P1-a", *at, "--breaks", "reads every tenant", "--blocking"
    )
    minor = tm(
        root,
        "finding",
        "add",
        "S1-P1-a",
        "--at",
        "core/a.py:n",
        "--breaks",
        "n hides its unit",
        "--minor",
        "--rule",
        "a quantity names its unit",
    )
    assert (blocking.stdout, minor.stdout) == ("1\n", "2\n")
    refused = tm(root, "task", "review", "S1-P1-a", "--approve")
    assert refused.exit_code == 1 and "#1: reject it" in refused.output
    assert tm(root, "task", "review", "S1-P1-a", "--reject").exit_code == 0
    assert get(root, "S1-P1-a")["verdict"] == "1 blocking, 1 minor open"

    code, step = start(root, "S1-P1-a")
    assert (code, step["action"]) == (0, "fix")
    worktree = Path(step["worktree"])
    (worktree / "a.py").write_text("scoped = True\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "scope the read")
    sha = git(worktree, "rev-parse", "HEAD")
    assert tm(root, "task", "update", "S1-P1-a", "--set", 'declared_files=["a.py"]').exit_code == 0
    unanswered = tm(root, "task", "complete", "S1-P1-a")
    assert unanswered.exit_code == 1 and "unanswered findings #1, #2" in unanswered.output
    assert tm(root, "finding", "close", "S1-P1-a", "1", "--commit", sha).exit_code == 0
    evidence = ("--evidence", "the unit is in the type: grep -n 'n:' core/a.py")
    assert tm(root, "finding", "dispute", "S1-P1-a", "2", *evidence).exit_code == 0
    assert tm(root, "finding", "list", "S1-P1-a", "--open", "--json").stdout.strip() == "[]"
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0

    listed = json.loads(tm(root, "finding", "list", "S1-P1-a", "--json").stdout)
    assert [(f["number"], f["severity"], f["state"], f["answer"], f["rule"]) for f in listed] == [
        (1, "blocking", "closed", sha, None),
        (2, "minor", "disputed", evidence[1], "a quantity names its unit"),
    ]
    table = tm(root, "finding", "list", "S1-P1-a")
    assert table.exit_code == 0 and "reads every tenant" in table.stdout
    missing = tm(root, "finding", "list", "S1-P1-z")
    assert missing.exit_code == 1 and "S1-P1-z" in missing.output
    events = json.loads(tm(root, "audit", "list", "--json").stdout)
    assert [e["command"] for e in events if e["command"].startswith("finding")] == [
        "finding disputed",
        "finding closed",
        "finding add",
        "finding add",
    ]


def test_a_release_returns_the_node_with_a_step_failure_or_the_dependency_it_waits_on(
    root: Path,
) -> None:
    assert start(root, "S1-P1-a")[0] == 0
    assert tm(root, "task", "release", "S1-P1-a").exit_code == 0
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 1)

    tm(root, "task", "add", "c", "--plan", "S1-P1", "--slug", "c")
    tm(root, "task", "update", "S1-P1-c", "--repo", "core")
    assert start(root, "S1-P1-c")[0] == 0
    bare = tm(root, "task", "release", "S1-P1-c", "--blocked")
    assert bare.exit_code == 2 and "--depends" in bare.output
    named = tm(root, "task", "release", "S1-P1-c", "--blocked", "--depends", "S1-P1-a")
    assert named.exit_code == 0, named.output
    doc = get(root, "S1-P1-c")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 0)
    assert [d["id"] for d in doc["depends_on"]] == ["S1-P1-a"]


def test_an_expired_lease_is_swept_back_to_the_status_it_was_claimed_from(root: Path) -> None:
    assert start(root, "S1-P1-a", "--ttl", "1")[0] == 0
    with sqlite3.connect(root / ".taskmanager" / "state.db") as db:
        db.execute(
            "UPDATE leases SET last_heartbeat = ?",
            (to_db_timestamp(datetime(2000, 1, 1, tzinfo=UTC)),),
        )
    swept = tm(root, "run", "sweep")
    assert swept.exit_code == 0 and "S1-P1-a" in swept.output
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 1)


def test_defer_reopen_and_abandon_each_record_their_note(root: Path) -> None:
    assert tm(root, "task", "defer", "S1-P1-a", "--note", "after the launch").exit_code == 0
    doc = get(root, "S1-P1-a")
    assert doc["status"] == "DEFERRED" and "deferral" in doc["sections"]
    assert tm(root, "task", "reopen", "S1-P1-a", "--note", "launch done").exit_code == 0
    doc = get(root, "S1-P1-a")
    assert doc["status"] == "READY" and "reopen" in doc["sections"]
    assert tm(root, "task", "abandon", "S1-P1-a", "--note", "dropped").exit_code == 0
    doc = get(root, "S1-P1-a")
    assert doc["status"] == "ABANDONED" and "abandonment" in doc["sections"]
    assert tm(root, "task", "defer", "S1-P1-b").exit_code == 2


def test_reset_moves_a_node_to_a_stable_status_and_refuses_a_step_status(root: Path) -> None:
    ok = tm(root, "task", "reset", "S1-P1-a", "--to", "IMPLEMENTED", "--note", "repair")
    assert ok.exit_code == 0, ok.output
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["state"]) == ("IMPLEMENTED", "WAITING_REVIEW")
    refused = tm(root, "task", "reset", "S1-P1-a", "--to", "REVIEWING", "--note", "x")
    assert refused.exit_code == 1
    assert get(root, "S1-P1-a")["status"] == "IMPLEMENTED"


def test_condition_add_and_remove_and_prose_is_refused(root: Path) -> None:
    added = tm(
        root,
        "task",
        "condition",
        "add",
        "S1-P1-a",
        "--needs",
        "staging up",
        "--command",
        "true",
        "--stage",
        "landing",
    )
    assert added.exit_code == 0, added.output
    conditions = get(root, "S1-P1-a")["conditions"]
    assert [(c["needs"], c["command"], c["stage"]) for c in conditions] == [
        ("staging up", "true", "landing")
    ]
    idx = str(conditions[0]["idx"])
    assert tm(root, "task", "condition", "remove", "S1-P1-a", idx).exit_code == 0
    assert get(root, "S1-P1-a")["conditions"] == []
    prose = tm(
        root,
        "task",
        "condition",
        "add",
        "S1-P1-a",
        "--needs",
        "sign-off",
        "--command",
        "the design is signed off",
    )
    assert prose.exit_code == 1 and "decision" in prose.output


def test_task_update_sets_flags_merge_requires_and_land_order(root: Path) -> None:
    plan = tm(root, "task", "update", "S1-P1", "--review", "--fix", "--land-order", "core,web")
    assert plan.exit_code == 0, plan.output
    tm(root, "task", "add", "d", "--plan", "S1-P1", "--slug", "d")
    task = tm(
        root,
        "task",
        "update",
        "S1-P1-d",
        "--review",
        "--merge",
        "parent",
        "--no-fix",
        "--requires",
        "figma,browser",
    )
    assert task.exit_code == 0, task.output
    d = get(root, "S1-P1-d")
    assert (d["review"], d["fix"], d["merge"], d["requires"]) == (
        True,
        False,
        "parent",
        ["figma", "browser"],
    )
    assert get(root, "S1-P1")["land_order"] == ["core", "web"]
    refused = tm(root, "task", "update", "S1-P1-a", "--no-review")
    assert refused.exit_code == 1 and "fix needs review" in refused.output, refused.output
    assert get(root, "S1-P1-a")["review"] is True


def test_the_wave_discovers_what_it_is_told_to_hold_and_takes_no_release_flag(root: Path) -> None:
    base = ["wave", "discover", "--session", "s"]
    for extra in ([], ["--spec", "S1"]):
        res = tm(root, *base, *extra)
        assert res.exit_code == 0, res.output
        payload, check = res.stdout.rstrip("\n").split("\n")
        data = json.loads(payload)
        assert "S1-P1-a" in [c["id"] for c in data["chosen"]]
        assert check == f"__CHECK n={len(data['chosen'])} h={djb2(payload)}"
    assert tm(root, *base, "--release", "S1-P1-a").exit_code == 2

    approved(root, "S1-P1-a")

    def batch(*extra: str) -> dict[str, Any]:
        res = tm(root, *base, *extra)
        assert res.exit_code == 0, res.output
        doc: dict[str, Any] = json.loads(res.stdout.split("\n")[0])
        return doc

    offered = batch()
    assert [(c["id"], c["action"]) for c in offered["chosen"]] == [("S1-P1-a", "merge")]
    held = batch("--hold-merge", "S1-P1-a", "--hold-merge", "S1-P1-b")
    assert held["chosen"] == []
    assert "S1-P1-a: merge held by the dispatcher" in held["held"]


def test_a_verb_naming_nothing_it_can_act_on_prints_it_and_exits_1(root: Path) -> None:
    for verb in ("start", "stop", "release", "heartbeat"):
        res = tm(root, "run", verb, "X")
        assert res.exit_code == 2 and "No such command" in res.output
    res = tm(root, "job", "status", "nope")
    assert res.exit_code == 1 and "nope" in res.output
    res = tm(root, "land", "start", "NOPE")
    assert res.exit_code == 1 and "NOPE" in res.output
    tm(root, "task", "add", "c", "--plan", "S1-P1", "--slug", "c", "--merge", "parent")
    res = tm(root, "task", "reset", "S1-P1-c", "--to", "COMPLETED", "--note", "done by hand")
    assert res.exit_code == 1 and "no target_repo" in res.output, res.output
    assert get(root, "S1-P1-c")["status"] == "READY"
    bad = tm(
        root,
        "verify",
        "add",
        "S1-P1-c",
        "--type",
        "test_command",
        "--target",
        "git show origin/main:x",
    )
    assert bad.exit_code == 1 and "origin/main" in bad.output, bad.output
    assert get(root, "S1-P1-c")["verifications"] == []
    unknown = tm(root, "verify", "add", "NOPE", "--type", "file_exists", "--target", "x")
    assert unknown.exit_code == 1 and "NOPE" in unknown.output
    assert unknown.exception is None or isinstance(unknown.exception, SystemExit)


def test_init_archive_moves_a_pre_lifecycle_estate_aside_and_starts_fresh(tmp_path: Path) -> None:
    old = tmp_path / ".taskmanager"
    old.mkdir()
    conn = sqlite3.connect(old / "spec.db")
    conn.execute("CREATE TABLE nodes (id TEXT PRIMARY KEY)")
    conn.commit()
    conn.close()
    refused = tm(tmp_path, "spec", "list")
    assert refused.exit_code == 1 and "tm init --archive" in refused.output
    assert "Traceback" not in refused.output
    res = tm(tmp_path, "init", "--archive")
    assert res.exit_code == 0, res.output
    archives = sorted(old.glob("archive-*"))
    assert len(archives) == 1 and (archives[0] / "spec.db").is_file()
    assert (old / "state.db").is_file()
    assert tm(tmp_path, "spec", "list").exit_code == 0


def test_task_get_reads_a_merge_the_job_needs_an_agent_for(root: Path) -> None:
    db = DatabaseManager(root / ".taskmanager")
    node_repo, jobs = NodeRepository(db), JobRepository(db)
    node = node_repo.get_node("S1-P1-b")
    assert node is not None
    node.status, node.claimed_from = Status.MERGING, Status.IMPLEMENTED
    node_repo.save_node(node)
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-b", repo="core", target="main"))
    assert get(root, "S1-P1-b")["next_action"] is None
    jobs.set_state(job.model_copy(update={"state": JobState.NEEDS_AGENT}))
    assert get(root, "S1-P1-b")["next_action"] == "merge"


def test_job_status_waits_while_the_job_runs_and_returns_once_it_leaves_running(
    root: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock.into("taskmanager.cli.main")
    jobs = JobRepository(DatabaseManager(root / ".taskmanager"))
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-a", repo="core", target="main"))

    began = clock.monotonic()
    res = tm(root, "job", "status", job.id, "--wait", "2")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] == "running"
    assert clock.monotonic() - began == 2

    def finish(seconds: float) -> None:
        clock.advance(seconds)
        jobs.set_state(job.model_copy(update={"state": JobState.SUCCEEDED}))

    monkeypatch.setattr(cli_main.time, "sleep", finish)
    began = clock.monotonic()
    res = tm(root, "job", "status", job.id, "--wait", "60")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] == "succeeded"
    assert clock.monotonic() - began == 1


def test_land_start_on_a_node_no_merge_claim_holds_pushes_nothing(root: Path) -> None:
    core = root / "core"
    git(core, "checkout", "-q", "-b", "tm/S1-P1-a")
    (core / "a.py").write_text("x = 1\n")
    git(core, "add", "a.py")
    git(core, "commit", "-q", "-m", "a")
    git(core, "checkout", "-q", "main")
    before = git(core, "ls-remote", "origin", "refs/heads/main")

    for status in ("READY", "IMPLEMENTED"):
        if status != "READY":
            tm(root, "task", "reset", "S1-P1-a", "--to", status, "--note", "repair")
        res = tm(root, "land", "start", "S1-P1-a")
        assert res.exit_code == 1 and "merge claim" in res.output, res.output

    assert git(core, "ls-remote", "origin", "refs/heads/main") == before
    doc = get(root, "S1-P1-a")
    assert (doc["status"], doc["jobs"], doc["next_action"]) == ("IMPLEMENTED", [], "review")


def test_job_resume_in_another_agents_name_or_under_another_claims_token_is_refused(
    root: Path,
) -> None:
    assert start(root, "S1-P1-a")[0] == 0
    jobs = JobRepository(DatabaseManager(root / ".taskmanager"))
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-a", repo="core", target="main"))
    jobs.set_state(
        job.model_copy(update={"state": JobState.NEEDS_AGENT, "result": {"reason": "conflict"}})
    )
    other = tm(root, "job", "resume", job.id, "--agent", "agent-b")
    assert other.exit_code == 1 and "agent-b holds no live lease" in other.output, other.output
    stale = tm(root, "job", "resume", job.id, "--token", "not-this-claim")
    assert stale.exit_code == 1 and "not-this-claim" in stale.output, stale.output
    stored_job = jobs.get(job.id)
    assert stored_job is not None and stored_job.state == JobState.NEEDS_AGENT


def test_task_get_names_what_its_ancestors_wait_on(root: Path) -> None:
    assert tm(root, "plan", "add", "Q", "--spec", "S1", "--slug", "P2").exit_code == 0
    tm(root, "task", "add", "c", "--plan", "S1-P2", "--slug", "c")
    ops = create_container(root).get(Operations)
    ops.set_dependencies("S1-P2", ["S1-P1-a"], [])
    doc = get(root, "S1-P2-c")
    assert (doc["state"], doc["blocked_by"]) == ("BLOCKED_BY_TASK", ["S1-P1-a"])

    added = tm(root, "decision", "add", "Which way?", "--slug", "way", "--blocks", "S1-P2")
    assert added.exit_code == 0, added.output
    doc = get(root, "S1-P2-c")
    assert (doc["state"], doc["awaiting_decisions"]) == ("AWAITING_DECISION", ["decision-way"])


def test_next_leaves_out_a_task_whose_claim_condition_last_failed(root: Path) -> None:
    added = tm(root, "task", "condition", "add", "S1-P1-a", "--needs", "up", "--command", "false")
    assert added.exit_code == 0, added.output
    container = create_container(root)
    [condition] = container.get(NodeRepository).get_conditions("S1-P1-a")
    container.get(CacheRepository).put_condition("S1-P1-a", condition.idx, "false", 1)
    assert get(root, "S1-P1-a")["state"] == "BLOCKED_BY_CONDITION"
    ranked = json.loads(tm(root, "next", "--json").stdout)
    assert "S1-P1-a" not in [t["task_id"] for t in ranked]


def test_an_implement_records_checks_and_notes_and_completes_with_a_green_check_standing(
    root: Path,
) -> None:
    start(root, "S1-P1-a")
    deleted = ("--deleted", "core/a.py:guard")
    for flags in (
        (),
        ("--red", "test_guard", "--green"),
        ("--green", "--waive", "no guard"),
        ("--red", "test_guard", "--waive", "no guard"),
    ):
        res = tm(root, "check", "add", "S1-P1-a", *deleted, *flags)
        assert res.exit_code == 2, res.output
        assert "exactly one of --red <test>, --green or --waive <why>" in res.output
    green = tm(root, "check", "add", "S1-P1-a", *deleted, "--green")
    assert (green.exit_code, green.stdout.strip()) == (0, "1")
    note = tm(root, "note", "add", "S1-P1-a", "verify row 1 red: the gate needs docker")
    assert (note.exit_code, note.stdout.strip()) == (0, "1")

    red = tm(root, "check", "add", "S1-P1-a", *deleted, "--red", "test_guard")
    assert (red.exit_code, red.stdout.strip()) == (0, "2")
    waived = tm(root, "check", "add", "S1-P1-a", "--deleted", "core/b.py:3", "--waive", "a log")
    assert (waived.exit_code, waived.stdout.strip()) == (0, "3")
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0

    doc = get(root, "S1-P1-a")
    assert doc["checks"] == [
        {"number": 1, "deleted": "core/a.py:guard", "result": "green", "test": None},
        {"number": 2, "deleted": "core/a.py:guard", "result": "red", "test": "test_guard"},
        {"number": 3, "deleted": "core/b.py:3", "result": "waived", "test": "a log"},
    ]
    assert doc["notes"] == ["verify row 1 red: the gate needs docker"]
    listed = json.loads(tm(root, "check", "list", "S1-P1-a", "--json").stdout)
    assert listed == doc["checks"]
    table = tm(root, "check", "list", "S1-P1-a")
    assert table.exit_code == 0 and "test_guard" in table.stdout
    notes = tm(root, "note", "list", "S1-P1-a")
    assert notes.stdout == "1. verify row 1 red: the gate needs docker\n"
    for group in ("check", "note"):
        missing = tm(root, group, "list", "S1-P1-z")
        assert missing.exit_code == 1 and "S1-P1-z" in missing.output
    events = json.loads(tm(root, "audit", "list", "--json").stdout)
    assert [e["command"] for e in events if e["command"].split()[0] in ("check", "note")] == [
        "check add",
        "check add",
        "note add",
        "check add",
    ]


class _Wrapped:
    """The command `tm task heartbeat` wraps: each `wait` is one beat of its loop, running that
    beat's effect and timing out, and the beat that is an exit code ends the command."""

    def __init__(self, beats: list[Any]) -> None:
        self.beats = beats
        self.terminated = False
        self.waited = 0

    def wait(self, timeout: float | None = None) -> int:
        if self.terminated:
            return -15
        self.waited += 1
        beat = self.beats.pop(0)
        if isinstance(beat, int):
            return beat
        beat()
        raise subprocess.TimeoutExpired("wrapped", timeout or 0)

    def terminate(self) -> None:
        self.terminated = True


def _wrapping(monkeypatch: pytest.MonkeyPatch, *beats: Any) -> _Wrapped:
    wrapped = _Wrapped(list(beats))
    monkeypatch.setattr(
        cli_main,
        "subprocess",
        types.SimpleNamespace(
            Popen=lambda argv: wrapped,
            TimeoutExpired=subprocess.TimeoutExpired,
            SubprocessError=subprocess.SubprocessError,
        ),
    )
    return wrapped


def _heartbeat(root: Path, *args: str) -> Result:
    return runner.invoke(app, ["task", "heartbeat", *args, "-C", str(root), "--", "cmd"])


def _state(root: Path, sql: str) -> list[Any]:
    with sqlite3.connect(root / ".taskmanager" / "state.db") as db:
        return db.execute(sql).fetchall()


def test_heartbeat_keeps_the_lease_alive_while_its_command_runs_and_exits_with_its_code(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code, step = start(root, "S1-P1-a")
    assert code == 0
    (beat,) = _state(root, "SELECT last_heartbeat FROM leases")[0]
    old = to_db_timestamp(parse_db_datetime(beat) - timedelta(seconds=100))
    wrapped = _wrapping(
        monkeypatch, lambda: _state(root, f"UPDATE leases SET last_heartbeat = '{old}'"), 7
    )
    res = _heartbeat(root, "S1-P1-a", "--token", step["token"])
    assert res.exit_code == 7, res.output
    assert _state(root, "SELECT last_heartbeat FROM leases") != [(old,)]
    assert not wrapped.terminated


def test_heartbeat_runs_no_command_for_a_node_without_a_live_lease(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapped = _wrapping(monkeypatch, 0)
    res = _heartbeat(root, "S1-P1-a")
    assert res.exit_code == 1
    assert "No live lease on S1-P1-a" in res.output
    assert wrapped.waited == 0


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("DELETE FROM leases WHERE task_id='S1-P1-a'", "No live lease on S1-P1-a"),
        (
            "UPDATE leases SET token='successor' WHERE task_id='S1-P1-a'",
            "another claim holds it now",
        ),
        (f"PRAGMA user_version = {STATE_SCHEMA_VERSION + 1}", "restart it with the installed tm"),
    ],
)
def test_heartbeat_stops_its_command_once_its_lease_is_gone_or_the_estate_moves_on(
    root: Path, monkeypatch: pytest.MonkeyPatch, change: str, why: str
) -> None:
    """Without `--token`, the wrapper still extends only the claim it started under."""
    assert start(root, "S1-P1-a")[0] == 0
    wrapped = _wrapping(monkeypatch, lambda: _state(root, change))
    res = _heartbeat(root, "S1-P1-a")
    assert res.exit_code == 1, res.output
    assert why in res.output and "the command was stopped" in res.output
    assert wrapped.terminated


def test_the_web_body_shows_each_step_who_ran_it_how_it_ended_and_what_it_recorded(
    root: Path,
) -> None:
    ops = create_container(root).get(Operations)
    # Sensitive, so the fix is reviewed again and a second round runs.
    ops.update_node("S1-P1-a", frontmatter_set={"sensitive": "tenant"})

    def claim(agent: str) -> dict[str, Any]:
        res = tm(root, "task", "start", "S1-P1-a", "--agent", agent, "--session", "s")
        assert res.exit_code == 0, res.output
        step: dict[str, Any] = yaml.safe_load(res.stdout)
        return step

    claim("impl-1")
    tm(root, "check", "add", "S1-P1-a", "--deleted", "core/a.py:guard", "--red", "test_guard")
    tm(root, "note", "add", "S1-P1-a", "gate needs docker")
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0
    claim("rev-1")
    for severity, at in (("--blocking", "core/a.py:read"), ("--minor", "core/a.py:n")):
        tm(root, "finding", "add", "S1-P1-a", "--at", at, "--breaks", "b", severity)
    assert tm(root, "task", "review", "S1-P1-a", "--reject").exit_code == 0
    worktree = Path(claim("fix-1")["worktree"])
    (worktree / "a.py").write_text("scoped = True\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "scope the read")
    sha = git(worktree, "rev-parse", "HEAD")
    nodes = create_container(root).get(NodeRepository)
    node = nodes.get_node("S1-P1-a")
    assert node is not None
    nodes.save_node(
        node.model_copy(update={"frontmatter": {**node.frontmatter, "declared_files": ["a.py"]}})
    )
    tm(root, "finding", "close", "S1-P1-a", "1", "--commit", sha)
    tm(root, "finding", "dispute", "S1-P1-a", "2", "--evidence", "the unit is in the type")
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0
    claim("rev-2")
    assert tm(root, "finding", "reopen", "S1-P1-a", "1").exit_code == 0
    listed = json.loads(tm(root, "finding", "list", "S1-P1-a", "--open", "--json").stdout)
    assert [f["number"] for f in listed] == [1]
    assert tm(root, "task", "review", "S1-P1-a", "--reject").exit_code == 0

    steps = TestClient(create_app(root)).get("/api/nodes/S1-P1-a").json()["steps"]

    assert [(s["action"], s["agent"], s["outcome"], s["to"], s["round"]) for s in steps] == [
        ("implement", "impl-1", "complete", "IMPLEMENTED", None),
        ("review", "rev-1", "reject", "REVIEWED", 1),
        ("fix", "fix-1", "complete", "FIXED", None),
        ("review", "rev-2", "reject", "FAILED", 2),
    ]
    assert [s["items"] for s in steps] == [
        [{"kind": "check", "number": 1, "result": "red"}, {"kind": "note", "number": 1}],
        [
            {"kind": "raised", "number": 1, "severity": "blocking"},
            {"kind": "raised", "number": 2, "severity": "minor"},
        ],
        [
            {"kind": "closed", "number": 1, "answer": sha},
            {"kind": "disputed", "number": 2, "answer": "the unit is in the type"},
        ],
        [{"kind": "reopened", "number": 1, "answer": None}],
    ]
    assert all(s["started"] <= s["ended"] for s in steps)
    starts = [
        f"h{e.id}"
        for e in LedgerRepository(DatabaseManager(root / ".taskmanager")).events_of(["S1-P1-a"])[
            "S1-P1-a"
        ]
        if e.command == "task start"
    ]
    assert [s["start_id"] for s in steps] == starts
