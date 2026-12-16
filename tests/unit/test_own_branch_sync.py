import subprocess
from pathlib import Path

import pytest
import yaml
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    git,
    make_estate,
    on_branch,
    push_main,
    section,
    unsynced,  # noqa: F401
)
from support.owned import tok
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Outcome, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")


def waited(tmp_path: Path) -> tuple[Claims, MergeJobs, Path]:
    """X, under plan P, was claimed and released; tm/P then moved on by y.py."""
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(claims, "P", NodeKind.PLAN, review=True, fix=True)
    add(claims, "X", parent="P", merge=Merge.PARENT)
    branch_at(api, "tm/P")
    first = claims.start("X", "implementer", "s1")
    assert first.worktree is not None
    claims.release("X", token=tok(claims, "X"))
    on_branch(api, "tm/P", "y.py", "landed\n")
    return claims, attach_landing(claims), Path(first.worktree)


def synced(claims: Claims, landing: MergeJobs) -> None:
    own = claims.own_sync_unit("X")
    assert own is not None
    job = landing.start_sync("X", [own])
    assert landing.run(job) == JobState.SUCCEEDED


def test_a_reused_task_branch_lacking_its_base_head_is_synced_with_it(tmp_path: Path) -> None:
    claims, landing, _worktree = waited(tmp_path)
    api = claims.root / "api"

    assert claims.own_sync_unit("X") == ("tm/P", "tm/X", "api", True)
    synced(claims, landing)

    git(api, "merge-base", "--is-ancestor", "tm/P", "tm/X")
    assert claims.own_sync_unit("X") is None
    again = claims.start("X", "implementer", "s1")
    assert again.action == Action.IMPLEMENT
    assert again.worktree is not None
    assert (Path(again.worktree) / "y.py").read_text() == "landed\n"


def test_a_claim_of_a_reused_branch_lacking_its_base_head_syncs_it_before_the_step(
    tmp_path: Path,
) -> None:
    claims, landing, worktree = waited(tmp_path)

    held = claims.start("X", "implementer", "s1")

    assert (held.action, held.reason) == (Action.BLOCKED, "syncing tm/X")
    assert held.job is not None
    assert not (worktree / "y.py").exists()
    assert landing.run(held.job) == JobState.SUCCEEDED
    again = claims.start("X", "implementer", "s1")
    assert again.action == Action.IMPLEMENT
    assert (worktree / "y.py").read_text() == "landed\n"


def test_a_claim_after_its_sync_names_the_dead_run_s_edits_it_set_aside(tmp_path: Path) -> None:
    claims, landing, worktree = waited(tmp_path)
    (worktree / "README.md").write_text("dead run\n")
    aside = worktree.with_name(f"{worktree.name}@1").resolve()
    held = claims.start("X", "implementer", "s1")
    assert held.job is not None
    assert landing.run(held.job) == JobState.SUCCEEDED
    claims.start("X", "implementer", "s1")
    (worktree / "notes.txt").write_text("left in the fresh tree\n")
    claims.release("X", token=tok(claims, "X"))

    res = CliRunner().invoke(
        cli_app,
        ["task", "start", "X", "--agent", "implementer", "--session", "s1", "-C", str(claims.root)],
    )

    assert res.exit_code == 0, res.output
    claimed = yaml.safe_load(res.output)
    assert claimed["worktree"] == str(worktree)
    assert claimed["uncommitted"] == {"api": ["notes.txt", str(aside / "README.md")]}


def test_a_reused_worktree_with_uncommitted_changes_is_set_aside_before_its_sync(
    tmp_path: Path,
) -> None:
    claims, landing, worktree = waited(tmp_path)
    (worktree / "README.md").write_text("dead run\n")
    (worktree / "notes.txt").write_text("draft\n")
    aside = worktree.with_name(f"{worktree.name}@1")

    synced(claims, landing)

    assert not worktree.exists()
    assert (aside / "README.md").read_text() == "dead run\n"
    assert (aside / "notes.txt").read_text() == "draft\n"
    assert git(aside, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert (
        f"api: tm/X worktree with uncommitted changes set aside at {aside}: README.md, notes.txt"
    ) in section(claims, "X", "merge")

    again = claims.start("X", "implementer", "s1")
    assert again.worktree == str(worktree)
    assert (worktree / "y.py").is_file()
    assert gitops.uncommitted_paths(worktree) == []
    assert claims.set_aside_changes(again.worktrees) == {
        "api": [str(aside.resolve() / "README.md"), str(aside.resolve() / "notes.txt")]
    }


def test_a_second_dead_run_s_edits_take_the_next_free_name(tmp_path: Path) -> None:
    claims, landing, worktree = waited(tmp_path)
    api = claims.root / "api"
    (worktree / "README.md").write_text("first run\n")
    synced(claims, landing)
    claims.start("X", "implementer", "s1")
    (worktree / "README.md").write_text("second run\n")
    claims.release("X", token=tok(claims, "X"))
    on_branch(api, "tm/P", "w.py", "landed again\n")

    synced(claims, landing)

    assert (worktree.with_name(f"{worktree.name}@1") / "README.md").read_text() == "first run\n"
    assert (worktree.with_name(f"{worktree.name}@2") / "README.md").read_text() == "second run\n"


def test_a_clean_reused_worktree_stays_and_moves_with_its_branch(tmp_path: Path) -> None:
    claims, landing, worktree = waited(tmp_path)

    synced(claims, landing)

    assert (worktree / "y.py").read_text() == "landed\n"
    assert not worktree.with_name(f"{worktree.name}@1").exists()
    assert "set aside" not in section(claims, "X", "merge")


def test_a_task_landing_at_the_top_takes_in_its_fetched_target(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(claims, "T")
    branch_at(api, "tm/T")
    fetched = git(api, "rev-parse", "origin/main")
    push_main(api, "z.py", "moved\n")
    git(api, "update-ref", "refs/remotes/origin/main", fetched)

    assert claims.own_sync_unit("T") == ("origin/main", "tm/T", "api", True)
    landing = attach_landing(claims)
    job = landing.start_sync("T", [("origin/main", "tm/T", "api", True)])
    assert landing.run(job) == JobState.SUCCEEDED
    git(api, "merge-base", "--is-ancestor", "origin/main", "tm/T")


def test_a_merge_fix_takes_in_the_base_its_branch_lacks(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(claims, "T", status=Status.REVIEWED, outcome=Outcome.MERGE_FAILED)
    on_branch(api, "tm/T", "t.py", "own\n")
    push_main(api, "z.py", "moved\n")

    assert claims.own_sync_unit("T") == ("origin/main", "tm/T", "api", True)


def test_a_fix_whose_branch_holds_nothing_past_its_base_is_cut_afresh_not_synced(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(claims, "T", status=Status.REVIEWED, outcome=Outcome.MERGE_FAILED)
    branch_at(api, "tm/T")
    push_main(api, "z.py", "moved\n")

    assert claims.own_sync_unit("T") is None


def test_no_own_unit_for_a_container_a_missing_branch_or_a_step_that_cuts_nothing(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path)
    api = claims.root / "api"
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.MERGE_FAILED,
    )
    add(claims, "N", parent="P", merge=Merge.PARENT)
    add(claims, "R", parent="P", merge=Merge.PARENT, status=Status.IMPLEMENTED)
    branch_at(api, "tm/P")
    branch_at(api, "tm/R")
    on_branch(api, "tm/P", "y.py", "landed\n")
    push_main(api, "z.py", "moved\n")

    assert claims.own_sync_unit("P") is None
    assert claims.own_sync_unit("N") is None
    assert claims.own_sync_unit("R") is None
    with pytest.raises(OperationError, match="needs no sync"):
        attach_landing(claims).start_sync("N", [])


def test_a_worktree_that_cannot_be_moved_is_put_back_and_the_sync_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, _landing, worktree = waited(tmp_path)
    (worktree / "README.md").write_text("dead run\n")

    def refuse(repo: Path, old: Path, new: Path) -> None:
        raise subprocess.CalledProcessError(128, ["git", "worktree", "move"], stderr="busy")

    monkeypatch.setattr(gitops, "move_worktree", refuse)

    with pytest.raises(OperationError, match=f"could not set aside {worktree} in api: busy"):
        claims.set_aside("X", "api", "tm/X")
    assert git(worktree, "rev-parse", "--abbrev-ref", "HEAD") == "tm/X"
    assert (worktree / "README.md").read_text() == "dead run\n"


def test_only_detached_trees_set_aside_from_the_handed_path_with_changes_are_named(
    tmp_path: Path,
) -> None:
    claims, _landing, worktree = waited(tmp_path)
    api = claims.root / "api"
    clean = worktree.with_name(f"{worktree.name}@1")
    dirty = worktree.with_name(f"{worktree.name}@2")
    retired = worktree.with_name(f"{worktree.name}@3")
    other = worktree.with_name(f"{worktree.name}-other@1")
    lone = worktree.with_name(f"{worktree.name}-lone@1")
    for tree in (clean, dirty, other, lone):
        git(api, "worktree", "add", "-q", "--detach", str(tree), "tm/P")
    branch_at(api, "tm/X@1", "tm/P")
    git(api, "worktree", "add", "-q", str(retired), "tm/X@1")
    for tree in (dirty, retired, other):
        (tree / "README.md").write_text("changed\n")

    assert claims.set_aside_changes({"api": str(worktree)}) == {
        "api": [str(dirty.resolve() / "README.md")]
    }
    assert claims.set_aside_changes({"api": str(lone.with_name(lone.name[:-2]))}) == {}
