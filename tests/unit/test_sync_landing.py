from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    gated,
    git,
    junit_gate,
    make_estate,
    on_branch,
    push_main,
    stored,
    unsynced,  # noqa: F401
)
from support.clock import FakeClock
from support.owned import job_tok, proved, tok

from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, FindingState, JobState, Merge, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing

pytestmark = pytest.mark.usefixtures("unsynced")

TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)


def lagging_parent(tmp_path: Path, config: ProjectConfig | None = None) -> tuple[Claims, Landing]:
    """X builds on tm/P and depends on Y, which landed on main after tm/P was cut."""
    claims = make_estate(tmp_path, config=config or gated("api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    branch_at(api, "tm/P")
    landed(api, "Y", "y.py")
    return claims, attach_landing(claims)


def landed(repo: Path, node_id: str, path: str, content: str = "landed\n") -> None:
    """`node_id`'s branch, merged onto main as its landing would leave it."""
    push_main(repo, path, content)
    branch_at(repo, f"tm/{node_id}")


def test_a_claim_on_a_lagging_parent_branch_syncs_main_in_before_implement_starts(
    tmp_path: Path,
) -> None:
    claims, landing = lagging_parent(tmp_path)
    api = claims.root / "api"

    first = claims.start("X", "implementer", "s1")

    assert first.action == Action.BLOCKED
    assert first.reason == "syncing tm/P"
    assert first.job is not None and first.job.startswith("sync-")
    held = stored(claims, "X")
    assert (held.status, held.claimed_from) == (Status.READY, None)
    lease = claims.runtime.get_lease("X")
    assert lease is not None and lease.action == Action.SYNC

    assert landing.run(first.job) == JobState.SUCCEEDED
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/P")
    assert claims.runtime.get_lease("X") is None
    assert stored(claims, "X").claimed_from is None

    second = claims.start("X", "implementer", "s1")
    assert second.action == Action.IMPLEMENT
    assert second.worktree is not None
    assert (Path(second.worktree) / "y.py").exists()


def test_a_sync_conflict_is_handed_to_an_agent_who_resolves_and_resumes(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    on_branch(api, "tm/P", "app.py", "parent\n")
    landed(api, "Y", "app.py", "main\n")
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    assert landing.run(first.job) == JobState.NEEDS_AGENT

    handed = claims.start("X", "resolver", "s2")

    assert (handed.action, handed.job, handed.branch) == (Action.SYNC, first.job, "tm/P")
    assert handed.worktree is not None
    worktree = Path(handed.worktree)
    (worktree / "app.py").write_text("both\n")
    git(worktree, "add", "app.py")
    git(worktree, "commit", "-q", "--no-edit")
    assert landing.resume(first.job, token=job_tok(landing, first.job)) == JobState.SUCCEEDED
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/P")
    assert git(api, "show", "tm/P:app.py") == "both"
    assert claims.start("X", "implementer", "s1").action == Action.IMPLEMENT


def test_a_red_parent_gate_stops_a_sync_for_an_agent(tmp_path: Path) -> None:
    red = ProjectConfig(
        repos={
            "api": RepoConfig(
                push=True,
                gates={
                    "main": TRUE,
                    "parent": Gate(
                        failing_pattern=r"^(FAIL \S+)$", command="exit 1", junit=None, timeout=60
                    ),
                },
            )
        }
    )
    claims, landing = lagging_parent(tmp_path, red)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None

    assert landing.run(first.job) == JobState.NEEDS_AGENT
    job = claims.jobs.get(first.job)
    assert job is not None and job.result["reason"] == "red"


def test_a_sync_its_agent_abandons_counts_one_step_failure(
    tmp_path: Path, clock: FakeClock
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    on_branch(api, "tm/P", "app.py", "parent\n")
    landed(api, "Y", "app.py", "main\n")
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    landing.run(first.job)
    assert claims.start("X", "resolver", "s2", ttl=1).action == Action.SYNC
    clock.into("taskmanager.db.runtime_repo").advance(2)

    assert claims.sweep() == ["X"]

    job = claims.jobs.get(first.job)
    assert job is not None and job.state == JobState.EXPIRED
    node = stored(claims, "X")
    assert (node.status, node.step_failures, node.claimed_from) == (Status.READY, 1, None)
    assert claims.runtime.get_lease("X") is None


def two_repo_container(tmp_path: Path, **columns: object) -> tuple[Claims, Landing]:
    config = ProjectConfig(
        repo_order=["api", "web"],
        repos={
            "api": RepoConfig(push=True, gates={"main": TRUE}),
            "web": RepoConfig(push=True, gates={"main": junit_gate(tmp_path)}),
        },
    )
    claims = make_estate(tmp_path, repos=("api", "web"), config=config)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
        **columns,
    )
    add(claims, "A", parent="P", repo="api", merge=Merge.PARENT, status=Status.COMPLETED)
    add(claims, "B", parent="P", repo="web", merge=Merge.PARENT, status=Status.COMPLETED)
    return claims, attach_landing(claims)


def test_a_container_lands_each_repository_in_order_and_only_what_is_left_after_a_failure(
    tmp_path: Path,
) -> None:
    claims, landing = two_repo_container(tmp_path)
    api, web = claims.root / "api", claims.root / "web"
    on_branch(api, "tm/P", "a.py", "a = 1\n")
    on_branch(web, "tm/P", "b.py", "b = 1\n")
    on_branch(web, "tm/P", "failing.txt", "broken\n")

    merge = claims.start("P", "merger", "s1")
    assert merge.job is not None
    assert landing.run(merge.job) == JobState.OWN_DEFECT

    node = stored(claims, "P")
    assert (node.status, node.outcome, node.merge_attempts) == (
        Status.REVIEWED,
        Outcome.MERGE_FAILED,
        1,
    )
    assert git(api, "show", "origin/main:a.py") == "a = 1"
    assert "b.py" not in git(web, "ls-tree", "--name-only", "origin/main").split()

    fix = claims.start("P", "fixer", "s1")
    assert fix.action == Action.FIX
    assert fix.worktree is not None
    assert fix.worktrees == {
        "api": str(Path(fix.worktree) / "api"),
        "web": str(Path(fix.worktree) / "web"),
    }
    green = commit(Path(fix.worktrees["web"]), "failing.txt", None, "web: gate green again")
    claims.answer_finding("P", 1, FindingState.CLOSED, green, token=tok(claims, "P"))
    proved(claims, "P")
    assert claims.complete("P", token=tok(claims, "P")) == Status.FIXED

    again = claims.start("P", "merger", "s1")
    assert again.job is not None
    assert landing.run(again.job) == JobState.SUCCEEDED

    assert stored(claims, "P").status == Status.COMPLETED
    git(api, "fetch", "-q", "origin")
    subjects = git(api, "log", "--first-parent", "--format=%s", "origin/main").splitlines()
    assert subjects.count("P: P") == 1
    assert git(web, "show", "origin/main:b.py") == "b = 1"
    first_job = claims.jobs.get(again.job)
    assert first_job is not None and first_job.result["next"]


def test_land_order_overrides_the_configured_repository_order(tmp_path: Path) -> None:
    claims, _ = two_repo_container(tmp_path, land_order=["web", "api"])

    merge = claims.start("P", "merger", "s1")

    assert merge.job is not None
    job = claims.jobs.get(merge.job)
    assert job is not None and job.repo == "web"


def test_a_later_repository_whose_landing_errors_stops_its_own_job_for_an_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing = two_repo_container(tmp_path)
    api, web = claims.root / "api", claims.root / "web"
    on_branch(api, "tm/P", "a.py", "a = 1\n")
    on_branch(web, "tm/P", "b.py", "b = 1\n")
    real = gitops.cut_worktree

    def unwritable_in_web(repo_dir: Path, path: Path, **kwargs: Any) -> Path:
        if repo_dir == web:
            raise OSError("no space left on device")
        return real(repo_dir, path, **kwargs)

    monkeypatch.setattr(gitops, "cut_worktree", unwritable_in_web)

    merge = claims.start("P", "merger", "s1")
    assert merge.job is not None
    assert landing.run(merge.job) == JobState.NEEDS_AGENT

    first = claims.jobs.get(merge.job)
    assert first is not None and first.state == JobState.SUCCEEDED
    following = claims.jobs.get(str(first.result["next"]))
    assert following is not None
    assert (following.repo, following.state, following.result["reason"]) == (
        "web",
        JobState.NEEDS_AGENT,
        "error",
    )
    lease = claims.runtime.get_lease("P")
    assert lease is not None and lease.ttl_seconds is None
    assert stored(claims, "P").status == Status.MERGING


def test_main_moving_after_a_sync_starts_no_second_sync_for_the_same_dependency(
    tmp_path: Path,
) -> None:
    claims, landing = lagging_parent(tmp_path)
    add(claims, "X2", parent="P", merge=Merge.PARENT, depends=("Y",))
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    assert landing.run(first.job) == JobState.SUCCEEDED

    push_main(claims.root / "api", "unrelated.py", "u = 1\n")

    assert claims.start("X2", "implementer", "s1").action == Action.IMPLEMENT


def test_a_dependency_landed_in_one_repository_syncs_no_other(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, repos=("api", "web"), config=gated("api", "web"))
    api, web = claims.root / "api", claims.root / "web"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, repo="web", depends=("Y",))
    branch_at(web, "tm/P")
    branch_at(api, "tm/P")
    landed(api, "Y", "y.py")
    push_main(web, "w.py", "w = 1\n")

    units = claims.sync_units(claims._sync_pairs("X", claims.snapshots.build()))

    assert units == [("origin/main", "tm/P", "api")]


def test_two_dependencies_landed_on_main_ask_for_one_sync_of_the_parent_branch(
    tmp_path: Path,
) -> None:
    claims, _ = lagging_parent(tmp_path)
    add(claims, "Y2", status=Status.COMPLETED)
    add(claims, "X3", parent="P", merge=Merge.PARENT, depends=("Y", "Y2"))
    landed(claims.root / "api", "Y2", "y2.py")

    pairs = claims._sync_pairs("X3", claims.snapshots.build())
    units = claims.sync_units(pairs)

    assert units == [("origin/main", "tm/P", "api")]


def test_two_dependencies_with_different_carriers_fetch_main_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, _ = lagging_parent(tmp_path)
    add(claims, "Y2", status=Status.COMPLETED)
    fetched: list[object] = []
    monkeypatch.setattr(gitops, "fetch", lambda *args: fetched.append(args))

    claims.sync_units([("TOP:main", "P", "Y"), ("TOP:main", "P", "Y2")])

    assert len(fetched) == 1


def test_a_sync_that_cannot_be_launched_stops_for_an_agent_instead_of_running_nowhere(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing = lagging_parent(tmp_path)

    def unlaunchable(job: object) -> None:
        raise OSError("fork failed")

    monkeypatch.setattr(landing, "_launch", unlaunchable)
    first = claims.start("X", "implementer", "s1")

    assert first.action == Action.BLOCKED
    assert first.job is not None
    job = claims.jobs.get(first.job)
    assert job is not None and (job.state, job.result["reason"]) == (JobState.NEEDS_AGENT, "error")
    lease = claims.runtime.get_lease("X")
    assert lease is not None and lease.ttl_seconds is None


def test_a_dependency_landed_as_main_s_tree_but_not_its_history_is_synced_once(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    branch_at(api, "tm/P")
    # A landing whose diff against main was already empty leaves tm/Y off main's history.
    on_branch(api, "tm/Y", "y.py", "y = 1\n")
    push_main(api, "y.py", "y = 1\n")
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.job is not None
    assert landing.run(first.job) == JobState.SUCCEEDED

    assert claims.start("X", "implementer", "s1").action == Action.IMPLEMENT
