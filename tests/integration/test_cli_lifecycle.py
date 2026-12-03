"""The lifecycle verbs of the CLI: claiming the next step, closing it, repair verbs,
conditions, jobs, discovery and the fresh-start archive."""

import json
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, JobState, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import STATE_SCHEMA_VERSION
from taskmanager.di.container import create_container
from taskmanager.engine.discovery import djb2
from taskmanager.engine.operations import Operations
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def estate(root: Path) -> None:
    """A spec, a plan and two tasks in the repository `core`, which has an `origin/main` and a
    main gate; `S1-P1-b` depends on `S1-P1-a`."""
    origin = root / "core.git"
    git(root, "init", "--bare", "-b", "main", str(origin))
    git(root, "clone", str(origin), str(root / "core"))
    work = root / "core"
    git(work, "config", "user.email", "ci@example.com")
    git(work, "config", "user.name", "CI")
    git(work, "commit", "--allow-empty", "-m", "init")
    git(work, "push", "origin", "HEAD:main")
    git(work, "fetch", "origin")
    assert tm(root, "init").exit_code == 0
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    tm(root, "task", "add", "b", "--plan", "S1-P1", "--slug", "b", "--depends-on", "S1-P1-a")
    for task in ("S1-P1-a", "S1-P1-b"):
        assert tm(root, "task", "update", task, "--repo", "core").exit_code == 0
    assert tm(root, "config", "set", "repos.core.gates.main.command", "true").exit_code == 0


def get(root: Path, node_id: str) -> dict[str, Any]:
    res = tm(root, "task", "get", node_id, "--json")
    assert res.exit_code == 0, res.output
    doc: dict[str, Any] = json.loads(res.stdout)
    return doc


def start(root: Path, node_id: str, *extra: str) -> tuple[int, dict[str, Any]]:
    res = tm(root, "task", "start", node_id, "--agent", "agent-a", "--session", "sess-1", *extra)
    return res.exit_code, yaml.safe_load(res.stdout)


def test_start_claims_implement_then_complete_and_a_review_that_approves(tmp_path: Path) -> None:
    estate(tmp_path)
    code, step = start(tmp_path, "S1-P1-a")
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
    assert step["worktree"] and Path(step["worktree"]).is_dir()
    assert tm(tmp_path, "task", "heartbeat", "S1-P1-a").exit_code == 0
    leases = json.loads(tm(tmp_path, "run", "list", "--json").stdout)["leases"]
    assert [(lease["task_id"], lease["action"]) for lease in leases] == [("S1-P1-a", "implement")]

    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["state"], doc["phase"], doc["lease"]) == (
        "IMPLEMENTED",
        "WAITING_REVIEW",
        "DISPATCHED",
        None,
    )

    code, step = start(tmp_path, "S1-P1-a")
    assert (code, step["action"]) == (0, "review")
    assert tm(tmp_path, "task", "review", "S1-P1-a", "--approve", "--clean").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["outcome"], doc["verdict"], doc["state"]) == (
        "REVIEWED",
        "approve",
        "nothing open",
        "WAITING_MERGE",
    )


def test_a_blocked_start_exits_3_and_writes_nothing(tmp_path: Path) -> None:
    estate(tmp_path)
    code, step = start(tmp_path, "S1-P1-b")
    assert code == 3
    assert step["action"] == "blocked" and step["reason"]
    doc = get(tmp_path, "S1-P1-b")
    assert (doc["status"], doc["state"], doc["lease"], doc["blocked_by"]) == (
        "READY",
        "BLOCKED_BY_TASK",
        None,
        ["S1-P1-a"],
    )


def test_review_needs_exactly_one_of_approve_and_reject(tmp_path: Path) -> None:
    estate(tmp_path)
    for flags in ([], ["--approve", "--reject"]):
        res = tm(tmp_path, "task", "review", "S1-P1-a", *flags)
        assert res.exit_code == 2 and "--approve or --reject" in res.output


def test_a_review_records_numbered_findings_and_its_fix_answers_each(tmp_path: Path) -> None:
    estate(tmp_path)
    start(tmp_path, "S1-P1-a")
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    start(tmp_path, "S1-P1-a")
    at = ("--at", "core/a.py:read")
    for flags in ([], ["--blocking", "--minor"]):
        res = tm(tmp_path, "finding", "add", "S1-P1-a", *at, "--breaks", "x", *flags)
        assert res.exit_code == 2 and "--blocking or --minor" in res.output
    blocking = tm(
        tmp_path, "finding", "add", "S1-P1-a", *at, "--breaks", "reads every tenant", "--blocking"
    )
    minor = tm(
        tmp_path,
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
    refused = tm(tmp_path, "task", "review", "S1-P1-a", "--approve")
    assert refused.exit_code == 1 and "#1: reject it" in refused.output
    assert tm(tmp_path, "task", "review", "S1-P1-a", "--reject").exit_code == 0
    assert get(tmp_path, "S1-P1-a")["verdict"] == "1 blocking, 1 minor open"

    code, step = start(tmp_path, "S1-P1-a")
    assert (code, step["action"]) == (0, "fix")
    worktree = Path(step["worktree"])
    (worktree / "a.py").write_text("scoped = True\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "scope the read")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=worktree, check=True, capture_output=True, text=True
    ).stdout.strip()
    assert (
        tm(tmp_path, "task", "update", "S1-P1-a", "--set", 'declared_files=["a.py"]').exit_code == 0
    )
    unanswered = tm(tmp_path, "task", "complete", "S1-P1-a")
    assert unanswered.exit_code == 1 and "unanswered findings #1, #2" in unanswered.output
    assert tm(tmp_path, "finding", "close", "S1-P1-a", "1", "--commit", sha).exit_code == 0
    evidence = ("--evidence", "the unit is in the type: grep -n 'n:' core/a.py")
    assert tm(tmp_path, "finding", "dispute", "S1-P1-a", "2", *evidence).exit_code == 0
    assert tm(tmp_path, "finding", "list", "S1-P1-a", "--open", "--json").stdout.strip() == "[]"
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0

    listed = json.loads(tm(tmp_path, "finding", "list", "S1-P1-a", "--json").stdout)
    assert [(f["number"], f["severity"], f["state"], f["answer"], f["rule"]) for f in listed] == [
        (1, "blocking", "closed", sha, None),
        (2, "minor", "disputed", evidence[1], "a quantity names its unit"),
    ]
    table = tm(tmp_path, "finding", "list", "S1-P1-a")
    assert table.exit_code == 0 and "reads every tenant" in table.stdout
    missing = tm(tmp_path, "finding", "list", "S1-P1-z")
    assert missing.exit_code == 1 and "S1-P1-z" in missing.output
    events = json.loads(tm(tmp_path, "audit", "list", "--json").stdout)
    assert [e["command"] for e in events if e["command"].startswith("finding")] == [
        "finding disputed",
        "finding closed",
        "finding add",
        "finding add",
    ]


def test_finding_reopen_opens_an_answered_finding_under_a_re_review(tmp_path: Path) -> None:
    estate(tmp_path)
    ops = create_container(tmp_path).get(Operations)
    ops.update_node("S1-P1-a", frontmatter_set={"sensitive": "tenant"})
    start(tmp_path, "S1-P1-a")
    tm(tmp_path, "task", "complete", "S1-P1-a")
    start(tmp_path, "S1-P1-a")
    tm(tmp_path, "finding", "add", "S1-P1-a", "--at", "a", "--breaks", "b", "--blocking")
    tm(tmp_path, "task", "review", "S1-P1-a", "--reject")
    start(tmp_path, "S1-P1-a")
    tm(tmp_path, "finding", "dispute", "S1-P1-a", "1", "--evidence", "read it")
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    assert start(tmp_path, "S1-P1-a")[1]["action"] == "review"

    assert tm(tmp_path, "finding", "reopen", "S1-P1-a", "1").exit_code == 0
    listed = json.loads(tm(tmp_path, "finding", "list", "S1-P1-a", "--open", "--json").stdout)
    assert [f["number"] for f in listed] == [1]


def test_release_blocked_writes_what_the_node_waits_on_and_returns_it(tmp_path: Path) -> None:
    estate(tmp_path)
    tm(tmp_path, "task", "add", "c", "--plan", "S1-P1", "--slug", "c")
    tm(tmp_path, "task", "update", "S1-P1-c", "--repo", "core")
    assert start(tmp_path, "S1-P1-c")[0] == 0
    bare = tm(tmp_path, "task", "release", "S1-P1-c", "--blocked")
    assert bare.exit_code == 2 and "--depends" in bare.output
    named = tm(tmp_path, "task", "release", "S1-P1-c", "--blocked", "--depends", "S1-P1-a")
    assert named.exit_code == 0, named.output
    doc = get(tmp_path, "S1-P1-c")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 0)
    assert [d["id"] for d in doc["depends_on"]] == ["S1-P1-a"]


def test_a_transient_release_counts_a_step_failure(tmp_path: Path) -> None:
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a")[0] == 0
    assert tm(tmp_path, "task", "release", "S1-P1-a").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 1)


def test_an_expired_lease_is_swept_back_to_the_status_it_was_claimed_from(tmp_path: Path) -> None:
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a", "--ttl", "1")[0] == 0
    time.sleep(1.2)
    swept = tm(tmp_path, "run", "sweep")
    assert swept.exit_code == 0 and "S1-P1-a" in swept.output
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["lease"], doc["step_failures"]) == ("READY", None, 1)


def test_defer_reopen_and_abandon_each_record_their_note(tmp_path: Path) -> None:
    estate(tmp_path)
    assert tm(tmp_path, "task", "defer", "S1-P1-a", "--note", "after the launch").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert doc["status"] == "DEFERRED" and "deferral" in doc["sections"]
    assert tm(tmp_path, "task", "reopen", "S1-P1-a", "--note", "launch done").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert doc["status"] == "READY" and "reopen" in doc["sections"]
    assert tm(tmp_path, "task", "abandon", "S1-P1-a", "--note", "dropped").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert doc["status"] == "ABANDONED" and "abandonment" in doc["sections"]
    assert tm(tmp_path, "task", "defer", "S1-P1-b").exit_code == 2


def test_reset_moves_a_node_to_a_stable_status_and_refuses_a_step_status(tmp_path: Path) -> None:
    estate(tmp_path)
    ok = tm(tmp_path, "task", "reset", "S1-P1-a", "--to", "IMPLEMENTED", "--note", "repair")
    assert ok.exit_code == 0, ok.output
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["state"]) == ("IMPLEMENTED", "WAITING_REVIEW")
    refused = tm(tmp_path, "task", "reset", "S1-P1-a", "--to", "REVIEWING", "--note", "x")
    assert refused.exit_code == 1
    assert get(tmp_path, "S1-P1-a")["status"] == "IMPLEMENTED"


def test_condition_add_and_remove_and_prose_is_refused(tmp_path: Path) -> None:
    estate(tmp_path)
    added = tm(
        tmp_path,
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
    conditions = get(tmp_path, "S1-P1-a")["conditions"]
    assert [(c["needs"], c["command"], c["stage"]) for c in conditions] == [
        ("staging up", "true", "landing")
    ]
    idx = str(conditions[0]["idx"])
    assert tm(tmp_path, "task", "condition", "remove", "S1-P1-a", idx).exit_code == 0
    assert get(tmp_path, "S1-P1-a")["conditions"] == []
    prose = tm(
        tmp_path,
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


def test_task_update_sets_flags_merge_requires_and_land_order(tmp_path: Path) -> None:
    # S1-P1-a can't take merge=parent here: S1-P1-b depends on it and stays merge=spec, and a
    # plan is implemented only once every child has landed, so that pair would deadlock the step
    # graph (S1-P1-b.start needs S1-P1.landed, which needs S1-P1-b.landed). An uninvolved sibling
    # exercises the same CLI write with no such cycle.
    estate(tmp_path)
    plan = tm(tmp_path, "task", "update", "S1-P1", "--review", "--fix", "--land-order", "core,web")
    assert plan.exit_code == 0, plan.output
    tm(tmp_path, "task", "add", "d", "--plan", "S1-P1", "--slug", "d")
    task = tm(
        tmp_path,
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
    d = get(tmp_path, "S1-P1-d")
    assert (d["review"], d["fix"], d["merge"], d["requires"]) == (
        True,
        False,
        "parent",
        ["figma", "browser"],
    )
    assert get(tmp_path, "S1-P1")["land_order"] == ["core", "web"]
    assert tm(tmp_path, "task", "update", "S1-P1-b", "--no-review").exit_code != 0
    assert get(tmp_path, "S1-P1-b")["review"] is True


@pytest.mark.parametrize("verb", ["start", "stop", "release", "heartbeat"])
def test_tm_run_takes_no_start_stop_release_or_heartbeat_subcommand(
    tmp_path: Path, verb: str
) -> None:
    assert tm(tmp_path, "init").exit_code == 0
    res = tm(tmp_path, "run", verb, "X")
    assert res.exit_code == 2 and "No such command" in res.output


def test_wave_discover_takes_an_optional_spec_and_has_no_release_flag(tmp_path: Path) -> None:
    estate(tmp_path)
    base = ["wave", "discover", "--session", "s", "--slots", "4", "--max-strong", "1"]
    for extra in ([], ["--spec", "S1"]):
        res = tm(tmp_path, *base, *extra)
        assert res.exit_code == 0, res.output
        payload, check = res.stdout.rstrip("\n").split("\n")
        data = json.loads(payload)
        assert "S1-P1-a" in [c["id"] for c in data["chosen"]]
        assert check == f"__CHECK n={len(data['chosen'])} h={djb2(payload)}"
    assert tm(tmp_path, *base, "--release", "S1-P1-a").exit_code == 2


def test_job_status_of_an_unknown_job_is_refused(tmp_path: Path) -> None:
    assert tm(tmp_path, "init").exit_code == 0
    res = tm(tmp_path, "job", "status", "nope")
    assert res.exit_code == 1 and "nope" in res.output


def test_land_start_refuses_an_unknown_node(tmp_path: Path) -> None:
    estate(tmp_path)
    res = tm(tmp_path, "land", "start", "NOPE")
    assert res.exit_code == 1 and "NOPE" in res.output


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


def test_lists_show_the_stored_status_the_display_and_the_phase(tmp_path: Path) -> None:
    estate(tmp_path)
    rows = json.loads(tm(tmp_path, "task", "list", "--json").stdout)
    assert {r["id"]: (r["status"], r["state"], r["phase"]) for r in rows} == {
        "S1-P1-a": ("READY", "READY", "QUEUED"),
        "S1-P1-b": ("READY", "BLOCKED_BY_TASK", "QUEUED"),
    }


def test_start_cuts_its_worktree_under_the_directory_it_is_given(tmp_path: Path) -> None:
    estate(tmp_path)
    wt_dir = (tmp_path / "scratch" / "worktrees").resolve()
    code, step = start(tmp_path, "S1-P1-a", "--worktree-dir", str(wt_dir))
    assert (code, step["action"]) == (0, "implement")
    worktree = Path(step["worktree"]).resolve()
    assert worktree.is_dir() and worktree.is_relative_to(wt_dir)
    assert isinstance(step["worktrees"], dict)
    assert all(Path(p).resolve().is_relative_to(wt_dir) for p in step["worktrees"].values())


def test_task_get_names_the_next_action_the_lifecycle_gives(tmp_path: Path) -> None:
    estate(tmp_path)
    assert [get(tmp_path, n)["next_action"] for n in ("S1-P1-a", "S1-P1-b", "S1-P1")] == [
        "implement",
        "implement",
        None,
    ]
    assert start(tmp_path, "S1-P1-a")[0] == 0
    assert get(tmp_path, "S1-P1-a")["next_action"] is None
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    assert get(tmp_path, "S1-P1-a")["next_action"] == "review"

    db = DatabaseManager(tmp_path / ".taskmanager")
    node_repo, jobs = NodeRepository(db), JobRepository(db)
    node = node_repo.get_node("S1-P1-b")
    assert node is not None
    node.status, node.claimed_from = Status.MERGING, Status.IMPLEMENTED
    node_repo.save_node(node)
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-b", repo="core", target="main"))
    assert get(tmp_path, "S1-P1-b")["next_action"] is None
    jobs.set_state(job.model_copy(update={"state": JobState.NEEDS_AGENT}))
    assert get(tmp_path, "S1-P1-b")["next_action"] == "merge"


def test_closing_or_releasing_a_step_in_another_agents_name_is_refused(tmp_path: Path) -> None:
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a")[0] == 0
    for verb in ("complete", "release"):
        res = tm(tmp_path, "task", verb, "S1-P1-a", "--agent", "agent-b")
        assert res.exit_code == 1, res.output
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["lease"]["agent_id"], doc["step_failures"]) == (
        "IMPLEMENTING",
        "agent-a",
        0,
    )
    assert tm(tmp_path, "task", "complete", "S1-P1-a", "--agent", "agent-a").exit_code == 0

    assert start(tmp_path, "S1-P1-a")[1]["action"] == "review"
    wrong = tm(tmp_path, "task", "review", "S1-P1-a", "--approve", "--clean", "--agent", "agent-b")
    assert wrong.exit_code == 1, wrong.output
    assert get(tmp_path, "S1-P1-a")["status"] == "REVIEWING"
    assert tm(tmp_path, "task", "release", "S1-P1-a", "--agent", "agent-a").exit_code == 0
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["lease"]) == ("IMPLEMENTED", None)


def test_job_status_waits_while_the_job_runs_and_returns_once_it_leaves_running(
    tmp_path: Path,
) -> None:
    estate(tmp_path)
    jobs = JobRepository(DatabaseManager(tmp_path / ".taskmanager"))
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-a", repo="core", target="main"))

    began = time.monotonic()
    res = tm(tmp_path, "job", "status", job.id, "--wait", "1")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] == "running"
    assert time.monotonic() - began >= 1

    def finish() -> None:
        time.sleep(0.5)
        own = JobRepository(DatabaseManager(tmp_path / ".taskmanager"))
        own.set_state(job.model_copy(update={"state": JobState.SUCCEEDED}))

    worker = threading.Thread(target=finish)
    worker.start()
    began = time.monotonic()
    res = tm(tmp_path, "job", "status", job.id, "--wait", "60")
    worker.join()
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] == "succeeded"
    assert time.monotonic() - began < 10


REMOVED_RUN_VERBS = re.compile(r"\btm run (start|stop|release|heartbeat)\b")


def test_no_guide_or_command_page_shows_a_removed_run_verb() -> None:
    repo = Path(__file__).resolve().parents[2]
    guides = sorted((repo / "src" / "taskmanager" / "guides").glob("*.md"))
    pages = [*guides, repo / "plugin" / "commands" / "task.md"]
    assert len(pages) == 11, pages
    shown = [
        f"{page.name}: {line}"
        for page in pages
        for line in page.read_text(encoding="utf-8").splitlines()
        if REMOVED_RUN_VERBS.search(line)
    ]
    assert shown == []


def approved(root: Path, node_id: str) -> None:
    assert start(root, node_id)[0] == 0
    assert tm(root, "task", "complete", node_id).exit_code == 0
    assert start(root, node_id)[1]["action"] == "review"
    assert tm(root, "task", "review", node_id, "--approve", "--clean").exit_code == 0


def test_a_step_closes_or_releases_only_under_the_token_its_claim_printed(tmp_path: Path) -> None:
    estate(tmp_path)
    code, step = start(tmp_path, "S1-P1-a")
    assert code == 0 and step["token"]
    wrong = tm(tmp_path, "task", "complete", "S1-P1-a", "--token", "not-this-claim")
    assert wrong.exit_code == 1 and "not-this-claim" in wrong.output
    assert tm(tmp_path, "task", "complete", "S1-P1-a", "--token", step["token"]).exit_code == 0

    first = step["token"]
    code, step = start(tmp_path, "S1-P1-a")
    assert (code, step["action"]) == (0, "review") and step["token"] != first
    stale = tm(tmp_path, "task", "review", "S1-P1-a", "--approve", "--clean", "--token", first)
    assert stale.exit_code == 1, stale.output
    assert tm(tmp_path, "task", "release", "S1-P1-a", "--token", first).exit_code == 1
    assert get(tmp_path, "S1-P1-a")["status"] == "REVIEWING"
    assert tm(tmp_path, "task", "release", "S1-P1-a", "--token", step["token"]).exit_code == 0
    assert get(tmp_path, "S1-P1-a")["status"] == "IMPLEMENTED"

    code, step = start(tmp_path, "S1-P1-a")
    ok = tm(tmp_path, "task", "review", "S1-P1-a", "--approve", "--clean", "--token", step["token"])
    assert ok.exit_code == 0, ok.output


def test_wave_discover_holds_only_the_merges_it_is_told_to_hold(tmp_path: Path) -> None:
    estate(tmp_path)
    approved(tmp_path, "S1-P1-a")
    base = ["wave", "discover", "--session", "s", "--slots", "4", "--max-strong", "1"]

    def batch(*extra: str) -> dict[str, Any]:
        res = tm(tmp_path, *base, *extra)
        assert res.exit_code == 0, res.output
        doc: dict[str, Any] = json.loads(res.stdout.split("\n")[0])
        return doc

    offered = batch()
    assert [(c["id"], c["action"]) for c in offered["chosen"]] == [("S1-P1-a", "merge")]
    held = batch("--hold-merge", "S1-P1-a", "--hold-merge", "S1-P1-b")
    assert held["chosen"] == []
    assert "S1-P1-a: merge held by the dispatcher" in held["held"]


def test_land_start_on_a_node_no_merge_claim_holds_pushes_nothing(tmp_path: Path) -> None:
    estate(tmp_path)
    core = tmp_path / "core"
    git(core, "checkout", "-q", "-b", "tm/S1-P1-a")
    (core / "a.py").write_text("x = 1\n")
    git(core, "add", "a.py")
    git(core, "commit", "-q", "-m", "a")
    git(core, "checkout", "-q", "main")
    before = subprocess.run(
        ["git", "ls-remote", "origin", "refs/heads/main"],
        cwd=core,
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    for status in ("READY", "IMPLEMENTED"):
        if status != "READY":
            tm(tmp_path, "task", "reset", "S1-P1-a", "--to", status, "--note", "repair")
        res = tm(tmp_path, "land", "start", "S1-P1-a")
        assert res.exit_code == 1 and "merge claim" in res.output, res.output

    after = subprocess.run(
        ["git", "ls-remote", "origin", "refs/heads/main"],
        cwd=core,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert after == before
    doc = get(tmp_path, "S1-P1-a")
    assert (doc["status"], doc["jobs"], doc["next_action"]) == ("IMPLEMENTED", [], "review")


def test_job_resume_in_another_agents_name_or_under_another_claims_token_is_refused(
    tmp_path: Path,
) -> None:
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a")[0] == 0
    jobs = JobRepository(DatabaseManager(tmp_path / ".taskmanager"))
    job = jobs.create(Job(kind=JobKind.LAND, node_id="S1-P1-a", repo="core", target="main"))
    jobs.set_state(
        job.model_copy(update={"state": JobState.NEEDS_AGENT, "result": {"reason": "conflict"}})
    )
    other = tm(tmp_path, "job", "resume", job.id, "--agent", "agent-b")
    assert other.exit_code == 1 and "agent-b holds no live lease" in other.output, other.output
    stale = tm(tmp_path, "job", "resume", job.id, "--token", "not-this-claim")
    assert stale.exit_code == 1 and "not-this-claim" in stale.output, stale.output
    stored_job = jobs.get(job.id)
    assert stored_job is not None and stored_job.state == JobState.NEEDS_AGENT


def test_verify_add_refuses_a_check_its_node_cannot_run_and_an_unknown_node(
    tmp_path: Path,
) -> None:
    estate(tmp_path)
    tm(tmp_path, "task", "add", "c", "--plan", "S1-P1", "--slug", "c", "--merge", "parent")
    bad = tm(
        tmp_path,
        "verify",
        "add",
        "S1-P1-c",
        "--type",
        "test_command",
        "--target",
        "git show origin/main:x",
    )
    assert bad.exit_code == 1 and "origin/main" in bad.output, bad.output
    assert get(tmp_path, "S1-P1-c")["verifications"] == []
    assert tm(tmp_path, "task", "update", "S1-P1-c", "--title", "c2").exit_code == 0
    unknown = tm(tmp_path, "verify", "add", "NOPE", "--type", "file_exists", "--target", "x")
    assert unknown.exit_code == 1 and "NOPE" in unknown.output
    assert unknown.exception is None or isinstance(unknown.exception, SystemExit)


def test_a_refused_task_update_prints_its_message_and_exits_1(tmp_path: Path) -> None:
    estate(tmp_path)
    res = tm(tmp_path, "task", "update", "S1-P1-a", "--no-review")
    assert res.exit_code == 1 and "fix needs review" in res.output, res.output


def test_task_get_names_what_its_ancestors_wait_on(tmp_path: Path) -> None:
    estate(tmp_path)
    assert tm(tmp_path, "plan", "add", "Q", "--spec", "S1", "--slug", "P2").exit_code == 0
    tm(tmp_path, "task", "add", "c", "--plan", "S1-P2", "--slug", "c")
    ops = create_container(tmp_path).get(Operations)
    ops.set_dependencies("S1-P2", ["S1-P1-a"], [])
    doc = get(tmp_path, "S1-P2-c")
    assert (doc["state"], doc["blocked_by"]) == ("BLOCKED_BY_TASK", ["S1-P1-a"])

    added = tm(tmp_path, "decision", "add", "Which way?", "--slug", "way", "--blocks", "S1-P2")
    assert added.exit_code == 0, added.output
    doc = get(tmp_path, "S1-P2-c")
    assert (doc["state"], doc["awaiting_decisions"]) == ("AWAITING_DECISION", ["decision-way"])


def test_a_completed_reset_of_a_task_with_no_repository_is_refused(tmp_path: Path) -> None:
    estate(tmp_path)
    tm(tmp_path, "task", "add", "c", "--plan", "S1-P1", "--slug", "c")
    res = tm(tmp_path, "task", "reset", "S1-P1-c", "--to", "COMPLETED", "--note", "done by hand")
    assert res.exit_code == 1 and "no target_repo" in res.output, res.output
    assert get(tmp_path, "S1-P1-c")["status"] == "READY"


def test_next_leaves_out_a_task_whose_claim_condition_last_failed(tmp_path: Path) -> None:
    estate(tmp_path)
    added = tm(
        tmp_path, "task", "condition", "add", "S1-P1-a", "--needs", "up", "--command", "false"
    )
    assert added.exit_code == 0, added.output
    container = create_container(tmp_path)
    [condition] = container.get(NodeRepository).get_conditions("S1-P1-a")
    container.get(CacheRepository).put_condition("S1-P1-a", condition.idx, "false", 1)
    assert get(tmp_path, "S1-P1-a")["state"] == "BLOCKED_BY_CONDITION"
    ranked = json.loads(tm(tmp_path, "next", "--json").stdout)
    assert "S1-P1-a" not in [t["task_id"] for t in ranked]


def test_an_implement_records_checks_and_notes_and_completes_with_a_green_check_standing(
    tmp_path: Path,
) -> None:
    estate(tmp_path)
    start(tmp_path, "S1-P1-a")
    deleted = ("--deleted", "core/a.py:guard")
    for flags in (
        (),
        ("--red", "test_guard", "--green"),
        ("--green", "--waive", "no guard"),
        ("--red", "test_guard", "--waive", "no guard"),
    ):
        res = tm(tmp_path, "check", "add", "S1-P1-a", *deleted, *flags)
        assert res.exit_code == 2, res.output
        assert "exactly one of --red <test>, --green or --waive <why>" in res.output
    green = tm(tmp_path, "check", "add", "S1-P1-a", *deleted, "--green")
    assert (green.exit_code, green.stdout.strip()) == (0, "1")
    note = tm(tmp_path, "note", "add", "S1-P1-a", "verify row 1 red: the gate needs docker")
    assert (note.exit_code, note.stdout.strip()) == (0, "1")

    red = tm(tmp_path, "check", "add", "S1-P1-a", *deleted, "--red", "test_guard")
    assert (red.exit_code, red.stdout.strip()) == (0, "2")
    waived = tm(tmp_path, "check", "add", "S1-P1-a", "--deleted", "core/b.py:3", "--waive", "a log")
    assert (waived.exit_code, waived.stdout.strip()) == (0, "3")
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0

    doc = get(tmp_path, "S1-P1-a")
    assert doc["checks"] == [
        {"number": 1, "deleted": "core/a.py:guard", "result": "green", "test": None},
        {"number": 2, "deleted": "core/a.py:guard", "result": "red", "test": "test_guard"},
        {"number": 3, "deleted": "core/b.py:3", "result": "waived", "test": "a log"},
    ]
    assert doc["notes"] == ["verify row 1 red: the gate needs docker"]
    listed = json.loads(tm(tmp_path, "check", "list", "S1-P1-a", "--json").stdout)
    assert listed == doc["checks"]
    table = tm(tmp_path, "check", "list", "S1-P1-a")
    assert table.exit_code == 0 and "test_guard" in table.stdout
    notes = tm(tmp_path, "note", "list", "S1-P1-a")
    assert notes.stdout == "1. verify row 1 red: the gate needs docker\n"
    for group in ("check", "note"):
        missing = tm(tmp_path, group, "list", "S1-P1-z")
        assert missing.exit_code == 1 and "S1-P1-z" in missing.output
    events = json.loads(tm(tmp_path, "audit", "list", "--json").stdout)
    assert [e["command"] for e in events if e["command"].split()[0] in ("check", "note")] == [
        "check add",
        "check add",
        "note add",
        "check add",
    ]


def _wrapped(root: Path, *args: str, script: str) -> Result:
    """`tm task heartbeat <args> -- python -c <script>`, the script run with the estate's state.db
    as its first argument."""
    db = str(root / ".taskmanager" / "state.db")
    cmd = [sys.executable, "-c", script, db]
    return runner.invoke(app, ["task", "heartbeat", *args, "-C", str(root), "--", *cmd])


# Reads the lease's heartbeat once the wrapped command starts, then exits 7 when a later
# heartbeat moves it, or 3 when its 30-second hang guard runs out first.
_SEES_A_HEARTBEAT = """
import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1])
hb = lambda: db.execute("SELECT last_heartbeat FROM leases WHERE task_id='S1-P1-a'").fetchone()[0]
first = hb()
end = time.monotonic() + 30
while time.monotonic() < end:
    if hb() != first:
        sys.exit(7)
    time.sleep(0.02)
sys.exit(3)
"""


def test_heartbeat_keeps_the_lease_alive_while_its_command_runs_and_exits_with_its_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("taskmanager.cli.main._BEAT_SECONDS", 0.05)
    estate(tmp_path)
    code, step = start(tmp_path, "S1-P1-a")
    assert code == 0
    res = _wrapped(tmp_path, "S1-P1-a", "--token", step["token"], script=_SEES_A_HEARTBEAT)
    assert res.exit_code == 7, res.output


def test_heartbeat_runs_no_command_for_a_node_without_a_live_lease(tmp_path: Path) -> None:
    estate(tmp_path)
    ran = tmp_path / "ran"
    res = _wrapped(tmp_path, "S1-P1-a", script=f"open({str(ran)!r}, 'w')")
    assert res.exit_code == 1
    assert "No live lease on S1-P1-a" in res.output
    assert not ran.exists()


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("DELETE FROM leases WHERE task_id='S1-P1-a'", "No live lease on S1-P1-a"),
        (
            "UPDATE leases SET token='successor' WHERE task_id='S1-P1-a'",
            "another claim holds it now",
        ),
    ],
)
def test_heartbeat_stops_its_command_once_the_lease_it_started_under_is_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, why: str
) -> None:
    """Without `--token`, the wrapper still extends only the claim it started under."""
    monkeypatch.setattr("taskmanager.cli.main._BEAT_SECONDS", 0.05)
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a")[0] == 0
    script = (
        "import sqlite3, sys, time\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        f'db.execute("{change}")\n'
        "db.commit()\n"
        "time.sleep(10)\n"
    )
    began = time.monotonic()
    res = _wrapped(tmp_path, "S1-P1-a", script=script)
    assert res.exit_code == 1, res.output
    assert why in res.output and "the command was stopped" in res.output
    assert time.monotonic() - began < 10


def test_heartbeat_stops_its_command_once_the_estate_moves_to_a_newer_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("taskmanager.cli.main._BEAT_SECONDS", 0.05)
    estate(tmp_path)
    assert start(tmp_path, "S1-P1-a")[0] == 0
    script = (
        "import sqlite3, sys, time\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        f"db.execute('PRAGMA user_version = {STATE_SCHEMA_VERSION + 1}')\n"
        "db.close()\n"
        "time.sleep(10)\n"
    )
    began = time.monotonic()
    res = _wrapped(tmp_path, "S1-P1-a", script=script)
    assert res.exit_code == 1, res.output
    assert "restart it with the installed tm" in res.output
    assert "the command was stopped" in res.output
    assert time.monotonic() - began < 10


def test_the_web_body_shows_each_step_who_ran_it_how_it_ended_and_what_it_recorded(
    tmp_path: Path,
) -> None:
    estate(tmp_path)
    ops = create_container(tmp_path).get(Operations)
    # Sensitive, so the fix is reviewed again and a second round runs.
    ops.update_node("S1-P1-a", frontmatter_set={"sensitive": "tenant"})

    def claim(agent: str) -> dict[str, Any]:
        res = tm(tmp_path, "task", "start", "S1-P1-a", "--agent", agent, "--session", "s")
        assert res.exit_code == 0, res.output
        step: dict[str, Any] = yaml.safe_load(res.stdout)
        return step

    claim("impl-1")
    tm(tmp_path, "check", "add", "S1-P1-a", "--deleted", "core/a.py:guard", "--red", "test_guard")
    tm(tmp_path, "note", "add", "S1-P1-a", "gate needs docker")
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    claim("rev-1")
    for severity, at in (("--blocking", "core/a.py:read"), ("--minor", "core/a.py:n")):
        tm(tmp_path, "finding", "add", "S1-P1-a", "--at", at, "--breaks", "b", severity)
    assert tm(tmp_path, "task", "review", "S1-P1-a", "--reject").exit_code == 0
    worktree = Path(claim("fix-1")["worktree"])
    (worktree / "a.py").write_text("scoped = True\n")
    git(worktree, "add", "a.py")
    git(worktree, "commit", "-q", "-m", "scope the read")
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=worktree, check=True, capture_output=True, text=True
    ).stdout.strip()
    nodes = create_container(tmp_path).get(NodeRepository)
    node = nodes.get_node("S1-P1-a")
    assert node is not None
    nodes.save_node(
        node.model_copy(update={"frontmatter": {**node.frontmatter, "declared_files": ["a.py"]}})
    )
    tm(tmp_path, "finding", "close", "S1-P1-a", "1", "--commit", sha)
    tm(tmp_path, "finding", "dispute", "S1-P1-a", "2", "--evidence", "the unit is in the type")
    assert tm(tmp_path, "task", "complete", "S1-P1-a").exit_code == 0
    claim("rev-2")
    tm(tmp_path, "finding", "reopen", "S1-P1-a", "1")
    assert tm(tmp_path, "task", "review", "S1-P1-a", "--reject").exit_code == 0

    steps = TestClient(create_app(tmp_path)).get("/api/nodes/S1-P1-a").json()["steps"]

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
        for e in LedgerRepository(DatabaseManager(tmp_path / ".taskmanager")).events_of(
            ["S1-P1-a"]
        )["S1-P1-a"]
        if e.command == "task start"
    ]
    assert [s["start_id"] for s in steps] == starts
