"""The fix of a container whose merge failed after its squash reached the target, claimed by the
real `Claims` and landed by the real `MergeJobs` on git repositories: the target gains one more
commit, and `tm/<id>` stays a fast-forward of every tip already pushed to a bare remote."""

import sys
from pathlib import Path

import pytest

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Finding
from taskmanager.core.status import (
    Action,
    FindingSource,
    FindingState,
    JobState,
    Merge,
    Outcome,
    Severity,
    Status,
)
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs

# The estate helpers sit beside the unit tests, with no __init__.py.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    Templates,
    add,
    attach_landing,
    commit,
    git,
    make_estate,
    on_branch,
    push_main,
    section,
    stored,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok

TRUE = Gate(failing_pattern=r"^(FAIL \S+)$", command="true", junit=None, timeout=60)
SPEC_FILE = "f.py"

pytestmark = pytest.mark.usefixtures("unsynced")


def spec_estate(tmp_path: Path, push: bool, content: str = "f\n") -> tuple[Claims, MergeJobs, Path]:
    repos = {"api": RepoConfig(push=push, gates={"main": TRUE})}
    claims = make_estate(tmp_path, config=ProjectConfig(repos=repos))
    add(
        claims,
        "S",
        NodeKind.SPEC,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "T", parent="S", merge=Merge.PARENT, status=Status.DONE)
    api = claims.root / "api"
    on_branch(api, "tm/S", SPEC_FILE, content)
    return claims, attach_landing(claims), api


def land(claims: Claims, landing: MergeJobs, node_id: str) -> tuple[str, JobState]:
    result = claims.start(node_id, "merger", "s1")
    assert result.action == Action.MERGE, result.reason
    assert result.job is not None
    return result.job, landing.run(result.job)


def build_landed(root: Path, push: bool, content: str) -> Claims:
    claims, landing, _api = spec_estate(root, push, content)
    assert land(claims, landing, "S")[1] == JobState.SUCCEEDED
    return claims


@pytest.fixture(scope="module")
def templates(tmp_path_factory: pytest.TempPathFactory) -> Templates:
    return Templates(tmp_path_factory.mktemp("templates"))


def landed_spec(
    templates: Templates, tmp_path: Path, push: bool, content: str = "f\n"
) -> tuple[Claims, MergeJobs, Path]:
    """S, reviewed, merged once onto the target."""
    claims = templates.copy(
        (push, content), lambda root: build_landed(root, push, content), tmp_path / "copy"
    )
    return claims, attach_landing(claims), claims.root / "api"


def merge_failed(claims: Claims, node_id: str) -> None:
    """`node_id`'s merge failed in another repository after its squash reached the target."""
    claims.nodes.save_node(
        stored(claims, node_id).model_copy(
            update={"status": Status.REVIEWED, "outcome": Outcome.MERGE_FAILED}
        )
    )
    claims.nodes.add_finding(
        Finding(
            node_id=node_id,
            source=FindingSource.MERGE,
            severity=Severity.BLOCKING,
            at="merge",
            breaks="breaks",
        )
    )


def claim_fix(claims: Claims, node_id: str) -> Path:
    result = claims.start(node_id, "fixer", "s1")
    assert result.action == Action.FIX, result.reason
    return Path(result.worktrees["api"])


def finish_fix(claims: Claims, node_id: str, sha: str) -> None:
    claims.answer_finding(node_id, 1, FindingState.CLOSED, sha, token=tok(claims, node_id))
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.FIXED


def remote_holding(tmp_path: Path, api: Path, branch: str) -> Path:
    remote = tmp_path / "pushed.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(api, "push", "-q", str(remote), branch)
    return remote


def assert_fast_forward_push(api: Path, remote: Path, branch: str, landed: str) -> None:
    """`branch` holds the earlier landing `landed` and pushes on top of what `remote` holds."""
    git(api, "merge-base", "--is-ancestor", landed, branch)
    held = git(remote, "rev-parse", branch)
    assert git(api, "merge-base", "--is-ancestor", held, branch) == ""
    git(api, "push", str(remote), branch)
    assert git(remote, "rev-parse", branch) == git(api, "rev-parse", branch)


def reland_after_a_fix(
    tmp_path: Path, claims: Claims, landing: MergeJobs, api: Path, name: str = "fix.py"
) -> Path:
    """Fails S's merge past its squash and lands its fix; returns the bare remote that held the
    branch before the fix."""
    remote = remote_holding(tmp_path, api, "tm/S")
    merge_failed(claims, "S")
    fixed = commit(claim_fix(claims, "S"), name, f"{name}\n", "fix")
    finish_fix(claims, "S", fixed)
    assert land(claims, landing, "S")[1] == JobState.SUCCEEDED
    return remote


def test_a_fix_landing_with_push_on_adds_one_commit_on_the_earlier_squash_and_the_branch_pushes_fast_forward(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=True)
    first = git(api, "rev-parse", "origin/main")
    base = git(api, "rev-parse", f"{first}^")
    remote = remote_holding(tmp_path, api, "tm/S")
    merge_failed(claims, "S")
    fixed = commit(claim_fix(claims, "S"), "fix.py", "fix\n", "fix")
    finish_fix(claims, "S", fixed)

    assert land(claims, landing, "S")[1] == JobState.SUCCEEDED

    assert git(api, "rev-list", "--count", f"{first}..origin/main") == "1"
    assert git(api, "rev-list", "--parents", "-n1", "origin/main").split()[1:] == [first]
    assert git(api, "rev-list", "--count", f"{base}..origin/main") == "2"
    assert git(api, "show", "origin/main:fix.py") == "fix"
    assert_fast_forward_push(api, remote, "tm/S", first)


def test_a_fix_landing_where_the_remote_holds_the_range_lands_on_top_and_the_branch_pushes_fast_forward(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=False)
    first = git(api, "rev-parse", "main")
    base = git(api, "rev-parse", f"{first}^")
    git(api, "push", "-q", "origin", "refs/heads/*:refs/heads/*")
    remote = remote_holding(tmp_path, api, "tm/S")
    merge_failed(claims, "S")
    fixed = commit(claim_fix(claims, "S"), "fix.py", "fix\n", "fix")
    finish_fix(claims, "S", fixed)

    assert land(claims, landing, "S")[1] == JobState.SUCCEEDED

    note = section(claims, "S", "merge")
    assert "fold skipped" in note and "holds the range" in note
    assert git(api, "rev-list", "--count", f"{base}..main") == "2"
    assert git(api, "rev-list", "--parents", "-n1", "main").split()[1:] == [first]
    assert_fast_forward_push(api, remote, "tm/S", first)


def test_a_folded_fix_landing_keeps_one_commit_of_the_spec_and_the_branch_pushes_fast_forward(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=False)
    first = git(api, "rev-parse", "main")
    base = git(api, "rev-parse", f"{first}^")

    remote = reland_after_a_fix(tmp_path, claims, landing, api)

    assert "fold skipped" not in section(claims, "S", "merge")
    assert git(api, "rev-list", "--count", f"{base}..main") == "1"
    assert git(api, "rev-list", "--parents", "-n1", "main").split()[1:] == [base]
    assert git(api, "show", "main:f.py") == "f"
    assert git(api, "show", "main:fix.py") == "fix.py"
    assert_fast_forward_push(api, remote, "tm/S", first)


def test_a_continued_branch_lands_clean_after_the_target_edits_its_line_again(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=True, content="a\nb\nc\nd\ne\n")
    push_main(api, SPEC_FILE, "a\nb1\nc\nd\ne\n")
    merge_failed(claims, "S")
    worktree = claim_fix(claims, "S")
    push_main(api, SPEC_FILE, "a\nb2\nc\nd\ne\n")
    fixed = commit(worktree, SPEC_FILE, "a\nb1\nc\nd\nE\n", "fix")
    finish_fix(claims, "S", fixed)

    _, state = land(claims, landing, "S")

    assert state == JobState.SUCCEEDED
    assert git(api, "show", "origin/main:f.py") == "a\nb2\nc\nd\nE"


def test_a_fix_that_commits_nothing_after_the_target_moved_lands_as_already_landed(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=True)
    merge_failed(claims, "S")
    worktree = claim_fix(claims, "S")
    moved = push_main(api, "other.py", "other\n")
    finish_fix(claims, "S", git(worktree, "rev-parse", "HEAD"))

    job_id, state = land(claims, landing, "S")

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["already_landed"] is True
    assert git(api, "rev-parse", "origin/main") == moved


def test_a_fix_whose_change_the_target_already_holds_lands_as_already_landed(
    templates: Templates, tmp_path: Path
) -> None:
    claims, landing, api = landed_spec(templates, tmp_path, push=True)
    merge_failed(claims, "S")
    worktree = claim_fix(claims, "S")
    fixed = commit(worktree, "fix.py", "fix\n", "fix")
    held = push_main(api, "fix.py", "fix\n")
    finish_fix(claims, "S", fixed)

    job_id, state = land(claims, landing, "S")

    assert state == JobState.SUCCEEDED
    job = claims.jobs.get(job_id)
    assert job is not None and job.result["already_landed"] is True
    assert git(api, "rev-parse", "origin/main") == held


def test_a_plans_fix_continues_its_branch_with_its_specs_branch_merged_in_and_lands_one_more_commit_there(
    tmp_path: Path,
) -> None:
    claims, landing, api = spec_estate(tmp_path, push=False)
    add(
        claims,
        "S-P",
        NodeKind.PLAN,
        parent="S",
        merge=Merge.PARENT,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "S-P-T", parent="S-P", merge=Merge.PARENT, status=Status.DONE)
    git(api, "branch", "-q", "--no-track", "tm/S-P", "tm/S")
    on_branch(api, "tm/S-P", "p.py", "p\n", base="tm/S")
    assert land(claims, landing, "S-P")[1] == JobState.SUCCEEDED
    assert "squash: api " in section(claims, "S-P", "merge")
    on_branch(api, "tm/S", "other.py", "other\n")
    moved = git(api, "rev-parse", "tm/S")
    old_tip = git(api, "rev-parse", "tm/S-P")
    assert stored(claims, "S-P").status == Status.DONE
    merge_failed(claims, "S-P")

    fixed = commit(claim_fix(claims, "S-P"), "fix.py", "fix\n", "fix")
    finish_fix(claims, "S-P", fixed)

    assert git(api, "merge-base", "--is-ancestor", old_tip, "tm/S-P") == ""
    assert git(api, "merge-base", "--is-ancestor", moved, "tm/S-P") == ""
    assert land(claims, landing, "S-P")[1] == JobState.SUCCEEDED
    assert git(api, "rev-list", "--count", f"{moved}..tm/S") == "1"
    assert git(api, "rev-list", "--parents", "-n1", "tm/S").split()[1:] == [moved]
    assert git(api, "show", "tm/S:fix.py") == "fix"
