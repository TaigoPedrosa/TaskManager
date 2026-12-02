from pathlib import Path

from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    gated,
    git,
    make_estate,
    on_branch,
    push_main,
    stored,
)
from test_landing import land, local_spec

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job
from taskmanager.core.status import Action, JobKind, JobState, Merge, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.landing import Landing


def squashed_spec(tmp_path: Path) -> tuple[Claims, Landing, Path]:
    """Spec S added a.py and b.py and landed squashed; an unrelated commit then moved main."""
    claims, landing, api = local_spec(tmp_path)
    on_branch(api, "tm/S", "a.py", "a\n")
    on_branch(api, "tm/S", "b.py", "b\n")
    assert land(claims, landing, "S")[1] == JobState.SUCCEEDED
    commit(api, "other.py", "other\n", "other spec")
    return claims, landing, api


def reland(claims: Claims, landing: Landing) -> tuple[str, JobState]:
    claims.nodes.save_node(
        stored(claims, "S").model_copy(update={"status": Status.FIXED, "fix_for": Outcome.REJECT})
    )
    return land(claims, landing, "S")


def test_a_fix_on_a_squashed_branch_lands_with_only_its_own_range_merged(tmp_path: Path) -> None:
    claims, landing, api = squashed_spec(tmp_path)
    on_branch(api, "tm/S", "a.py", "a fixed\n")

    assert reland(claims, landing)[1] == JobState.SUCCEEDED

    for path, content in (("a.py", "a fixed"), ("b.py", "b"), ("other.py", "other")):
        assert git(api, "show", f"main:{path}") == content
    assert git(api, "show", "main:f.py") == "f"


def test_the_post_squash_merge_has_the_target_head_and_the_branch_tip_as_parents(
    tmp_path: Path,
) -> None:
    claims, landing, api = squashed_spec(tmp_path)
    head = git(api, "rev-parse", "main")
    on_branch(api, "tm/S", "a.py", "a fixed\n")
    tip = git(api, "rev-parse", "tm/S")

    job_id, state = reland(claims, landing)

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None
    merged = git(api, "rev-list", "--parents", "-n1", str(job.result["merged"])).split()
    assert merged[1:] == [head, tip]


def test_a_landing_with_no_earlier_squash_keeps_the_history_merge(tmp_path: Path) -> None:
    _, landing, _ = local_spec(tmp_path)
    job = Job(kind=JobKind.LAND, node_id="S", repo="api", target="main")

    assert landing._squash_tip(job, [job], "tm/S", "main") is None


def test_a_tip_the_branch_no_longer_holds_keeps_the_history_merge(tmp_path: Path) -> None:
    claims, landing, api = squashed_spec(tmp_path)
    job = claims.jobs.for_node("S")[0]
    assert landing._squash_tip(job, [job], "tm/S", "main") == job.result["tip"]
    git(api, "branch", "-f", "tm/S", "main")

    assert landing._squash_tip(job, [job], "tm/S", "main") is None


def test_a_real_conflict_after_the_squash_is_handed_to_an_agent_with_its_paths(
    tmp_path: Path,
) -> None:
    claims, landing, api = squashed_spec(tmp_path)
    commit(api, "a.py", "a on main\n", "main edits a")
    on_branch(api, "tm/S", "a.py", "a on branch\n")

    job_id, state = reland(claims, landing)

    assert state == JobState.NEEDS_AGENT
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["reason"] == "conflict" and job.worktree
    worktree = Path(job.worktree)
    assert git(worktree, "diff", "--name-only", "--diff-filter=U") == "a.py"
    assert "<<<<<<<" in (worktree / "a.py").read_text()
    assert git(worktree, "rev-parse", "MERGE_HEAD") == git(api, "rev-parse", "tm/S")


def test_a_sync_after_a_squash_merges_only_the_range_after_it(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "Y", status=Status.COMPLETED)
    add(claims, "X", parent="P", merge=Merge.PARENT, depends=("Y",))
    on_branch(api, "tm/P", "a.py", "a\n")
    on_branch(api, "tm/P", "b.py", "b\n")
    tip = git(api, "rev-parse", "tm/P")
    squash = git(api, "commit-tree", f"{tip}^{{tree}}", "-p", "origin/main", "-m", "P: P")
    git(api, "push", "-q", "origin", f"{squash}:refs/heads/main")
    push_main(api, "other.py", "other\n")
    branch_at(api, "tm/Y")
    on_branch(api, "tm/P", "a.py", "a fixed\n")
    claims.jobs.create(
        Job(
            kind=JobKind.LAND,
            node_id="P",
            repo="api",
            target="main",
            state=JobState.SUCCEEDED,
            result={"squash": squash, "tip": tip},
        )
    )
    landing = attach_landing(claims)
    first = claims.start("X", "implementer", "s1")
    assert first.action == Action.BLOCKED and first.job is not None

    assert landing.run(first.job) == JobState.SUCCEEDED

    assert git(api, "show", "tm/P:a.py") == "a fixed"
    assert git(api, "show", "tm/P:other.py") == "other"
    assert gitops.is_ancestor(api, "origin/main", "tm/P")
