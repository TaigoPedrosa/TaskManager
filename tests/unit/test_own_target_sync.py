import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    gate_runs,
    git,
    junit_gate,
    make_estate,
    on_branch,
    push_main,
    stored,
    unsynced,  # noqa: F401
)
from support.closing import closed_with_test
from support.owned import job_tok, tok
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import (
    Action,
    DisplayStatus,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Status,
)
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.snapshot import DisplayView
from taskmanager.web.events import Row, event_view

pytestmark = pytest.mark.usefixtures("unsynced")

TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)


def logged(tmp_path: Path, *repos: str) -> ProjectConfig:
    """Every repository's `parent` gate logs the worktree it ran in."""
    gate = junit_gate(tmp_path)
    return ProjectConfig(
        repos={r: RepoConfig(push=True, gates={"main": TRUE, "parent": gate}) for r in repos}
    )


def container(tmp_path: Path, branch_file: str = "t.py") -> Claims:
    """Plan P lands on main; its task T is done and its review approved it, so P's one merge is
    its next step."""
    claims = make_estate(tmp_path, config=logged(tmp_path, "api"))
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "T", parent="P", merge=Merge.PARENT, status=Status.DONE)
    on_branch(claims.root / "api", "tm/P", branch_file, "branch\n")
    return claims


def shown(claims: Claims, node_id: str) -> str:
    return DisplayView(claims.snapshots).display(stored(claims, node_id))


def units_of(claims: Claims, job_id: str) -> list[list[object]]:
    job = claims.jobs.get(job_id)
    assert job is not None
    return list(job.result["units"])


def synced_rows(claims: Claims, node_id: str) -> list[Row]:
    return [
        Row("h", e)
        for e in claims.ops.ledger_repo.list_events(target_id=node_id)
        if e.command == "job sync"
    ]


def test_a_container_whose_target_moved_cleanly_takes_it_in_before_its_merge(
    tmp_path: Path,
) -> None:
    claims = container(tmp_path)
    api = claims.root / "api"
    push_main(api, "z.py", "moved\n")
    landing = attach_landing(claims)

    first = claims.start("P", "merger", "s1")

    assert (first.action, first.reason) == (Action.BLOCKED, "syncing tm/P")
    assert first.job is not None
    assert units_of(claims, first.job) == [["origin/main", "tm/P", "api", False]]
    assert stored(claims, "P").status == Status.REVIEWED
    assert shown(claims, "P") == DisplayStatus.BLOCKED_BY_SYNC
    assert landing.run(first.job) == JobState.SUCCEEDED
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/P")
    assert git(api, "show", "tm/P:z.py") == "moved"
    assert gate_runs(tmp_path) == []
    (row,) = synced_rows(claims, "P")
    assert row.event.payload["units"] == [
        {"kind": "own-target", "source": "origin/main", "branch": "tm/P", "repo": "api"}
    ]
    assert event_view(row, {})["body"] == ["Own target: `origin/main` into `tm/P` in api."]

    second = claims.start("P", "merger", "s1")

    assert second.action == Action.MERGE
    assert second.job is not None
    merge = claims.jobs.get(second.job)
    assert merge is not None and merge.kind == JobKind.MERGE
    assert stored(claims, "P").status == Status.MERGING


def test_a_container_whose_target_moved_with_a_conflict_is_resolved_on_its_branch_and_reviewed(
    tmp_path: Path,
) -> None:
    claims = container(tmp_path, "app.py")
    api = claims.root / "api"
    push_main(api, "app.py", "main\n")
    landing = attach_landing(claims)
    first = claims.start("P", "merger", "s1")
    assert first.job is not None
    assert units_of(claims, first.job) == [["origin/main", "tm/P", "api", False]]

    assert landing.run(first.job) == JobState.NEEDS_AGENT

    job = claims.jobs.get(first.job)
    assert job is not None and job.result["reason"] == "conflict"
    assert stored(claims, "P").status == Status.REVIEWED
    assert shown(claims, "P") == DisplayStatus.BLOCKED_BY_SYNC
    handed = claims.start("P", "resolver", "s2")
    assert (handed.action, handed.job, handed.branch) == (Action.SYNC, first.job, "tm/P")
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    assert landing.resume(first.job, token=job_tok(landing, first.job)) == JobState.SUCCEEDED
    assert git(api, "show", "tm/P:app.py") == "both"
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/P")
    assert gate_runs(tmp_path) == []
    assert stored(claims, "P").status == Status.REVIEWED

    again = claims.start("P", "merger", "s1")

    assert again.action == Action.REVIEW
    assert again.ranges == {"api": [f"{git(api, 'rev-parse', 'tm/P')}^!"]}
    assert stored(claims, "P").status == Status.REVIEWING


def test_a_container_whose_branch_holds_its_target_claims_its_merge_with_no_sync(
    tmp_path: Path,
) -> None:
    claims = container(tmp_path)
    attach_landing(claims)

    assert claims.own_target_units("P") == []
    claimed = claims.start("P", "merger", "s1")

    assert claimed.action == Action.MERGE
    assert not [j for j in claims.jobs.for_node("P") if j.kind == JobKind.SYNC]


def test_a_target_a_merge_already_moved_with_every_change_of_the_branch_needs_no_sync(
    tmp_path: Path,
) -> None:
    claims = container(tmp_path)
    api = claims.root / "api"
    push_main(api, "z.py", "moved\n")
    main = git(api, "rev-parse", "origin/main")
    tree = git(api, "merge-tree", "--write-tree", main, "tm/P")
    squash = git(api, "commit-tree", tree, "-p", main, "-m", "P: P")
    git(api, "push", "-q", "origin", f"{squash}:refs/heads/main")

    assert claims.own_target_units("P") == []


def test_a_container_takes_its_moved_target_in_before_its_review(tmp_path: Path) -> None:
    claims = container(tmp_path)
    with claims.nodes.transaction():
        claims.nodes.save_node(
            stored(claims, "P").model_copy(
                update={"status": Status.IMPLEMENTED, "outcome": None, "review_cycles": 0}
            )
        )
    push_main(claims.root / "api", "z.py", "moved\n")
    landing = attach_landing(claims)

    first = claims.start("P", "reviewer", "s1")

    assert (first.action, first.reason) == (Action.BLOCKED, "syncing tm/P")
    assert first.job is not None
    assert landing.run(first.job) == JobState.SUCCEEDED
    assert claims.start("P", "reviewer", "s1").action == Action.REVIEW


def test_own_target_units_fetch_the_top_target_and_skip_a_repository_without_the_branch(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, ("api", "web"), config=logged(tmp_path, "api", "web"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True, status=Status.IMPLEMENTED)
    add(claims, "TA", parent="P", repo="api", merge=Merge.PARENT, status=Status.DONE)
    add(claims, "TW", parent="P", repo="web", merge=Merge.PARENT, status=Status.DONE)
    on_branch(api, "tm/P", "t.py", "branch\n")
    fetched = git(api, "rev-parse", "origin/main")
    moved = push_main(api, "z.py", "moved\n")
    git(api, "update-ref", "refs/remotes/origin/main", fetched)
    push_main(claims.root / "web", "z.py", "moved\n")

    assert claims.own_target_units("P") == [("origin/main", "tm/P", "api", False)]
    assert git(api, "rev-parse", "origin/main") == moved


def test_a_container_landing_on_its_parent_takes_in_the_local_parent_branch_unfetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = make_estate(tmp_path, config=logged(tmp_path, "api"))
    api = claims.root / "api"
    add(claims, "S", NodeKind.SPEC, review=True, fix=True)
    add(claims, "P", NodeKind.PLAN, parent="S", merge=Merge.PARENT, status=Status.IMPLEMENTED)
    add(claims, "T", parent="P", merge=Merge.PARENT, status=Status.DONE)
    branch_at(api, "tm/S")
    on_branch(api, "tm/P", "t.py", "branch\n")
    assert claims.own_target_units("P") == []

    on_branch(api, "tm/S", "s.py", "parent\n")
    fetched: list[object] = []
    monkeypatch.setattr(gitops, "fetch", lambda *args: fetched.append(args))

    assert claims.own_target_units("P") == [("tm/S", "tm/P", "api", False)]
    assert fetched == []


def own_target(tmp_path: Path) -> tuple[Claims, str]:
    claims = container(tmp_path)
    push_main(claims.root / "api", "z.py", "moved\n")
    return claims, "P"


def dependency(tmp_path: Path) -> tuple[Claims, str]:
    """X builds on tm/P and depends on Y, which landed on main after tm/P was cut."""
    claims = make_estate(tmp_path, config=logged(tmp_path, "api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.DONE)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    branch_at(api, "tm/P")
    push_main(api, "y.py", "landed\n")
    branch_at(api, "tm/Y")
    return claims, "X"


def own_branch(tmp_path: Path) -> tuple[Claims, str]:
    """X, under plan P, was claimed and released; tm/P then moved on."""
    claims = make_estate(tmp_path, config=logged(tmp_path, "api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "X", parent="P", merge=Merge.PARENT)
    branch_at(api, "tm/P")
    claims.start("X", "implementer", "s1")
    claims.release("X", token=tok(claims, "X"))
    on_branch(api, "tm/P", "y.py", "landed\n")
    return claims, "X"


@pytest.mark.parametrize(
    ("build", "kind", "gated"),
    [(own_target, "own-target", 0), (dependency, "dependency", 1), (own_branch, "own-branch", 1)],
)
def test_one_sync_of_each_kind_runs_the_parent_gate_only_when_its_unit_is_gated(
    tmp_path: Path, build: Callable[[Path], tuple[Claims, str]], kind: str, gated: int
) -> None:
    claims, node_id = build(tmp_path)
    landing = attach_landing(claims)
    held = claims.start(node_id, "agent", "s1")
    assert held.action == Action.BLOCKED and held.job is not None

    assert landing.run(held.job) == JobState.SUCCEEDED

    assert len(gate_runs(tmp_path)) == gated
    (row,) = synced_rows(claims, node_id)
    assert [u["kind"] for u in row.event.payload["units"]] == [kind]


def test_a_parked_sync_job_stored_before_the_gate_migrates_and_resumes_to_its_end(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=logged(tmp_path, "api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "X", parent="P", merge=Merge.PARENT)
    branch_at(api, "tm/P")
    first = claims.start("X", "implementer", "s1")
    assert first.worktree is not None
    commit(Path(first.worktree), "app.py", "task\n", "task")
    claims.release("X", token=tok(claims, "X"))
    on_branch(api, "tm/P", "app.py", "parent\n")
    landing = attach_landing(claims)
    held = claims.start("X", "implementer", "s1")
    assert held.job is not None
    assert landing.run(held.job) == JobState.NEEDS_AGENT
    db_file = claims.root / ".taskmanager" / "state.db"
    claims.close()
    with closing(sqlite3.connect(db_file)) as conn:
        without_step(conn, "0005_merge_words")
        conn.commit()
        (raw,) = conn.execute("SELECT result_json FROM jobs WHERE id = ?", (held.job,)).fetchone()
        assert '"units": [["tm/P", "tm/X", "api"]]' in raw

    done = CliRunner().invoke(app, ["db", "migrate", "-C", str(claims.root)])

    assert done.exit_code == 0, done.output
    claims = closed_with_test(Claims.open(claims.root, claims.config))
    assert units_of(claims, held.job) == [["tm/P", "tm/X", "api", True]]
    landing = attach_landing(claims)
    handed = claims.start("X", "resolver", "s2")
    assert (handed.action, handed.job) == (Action.SYNC, held.job)
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    assert landing.resume(held.job, token=job_tok(landing, held.job)) == JobState.SUCCEEDED
    assert git(api, "show", "tm/X:app.py") == "both"
    assert len(gate_runs(tmp_path)) == 1
    assert claims.start("X", "implementer", "s1").action == Action.IMPLEMENT
