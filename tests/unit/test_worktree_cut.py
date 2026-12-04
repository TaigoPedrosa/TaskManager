"""`cut_worktree` registers and locks a tree before it checks anything out."""

import subprocess
from pathlib import Path

import pytest
from support.repos import Repo, git

from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import cut_worktree, worktree_entries

OWNER = CutOwner("lease", "T")


def cut(repo: Path, path: Path, **kwargs: object) -> Path:
    args: dict[str, object] = {
        "owner": OWNER,
        "branch": "tm/T",
        "base": "HEAD",
        "new_branch": True,
        "detach": False,
        "sparse": None,
    }
    return cut_worktree(repo, path, **{**args, **kwargs})  # type: ignore[arg-type]


def test_a_cut_runs_the_post_checkout_hook_as_a_plain_add_does(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.write_text('#!/bin/sh\necho "$1 $2 $3" > "$(git rev-parse --git-dir)/ran"\n')
    hook.chmod(0o755)
    path = repo.parent / "trees" / "T"

    cut(repo, path)

    ran = Path(git(path, "rev-parse", "--absolute-git-dir")) / "ran"
    assert ran.read_text().split() == ["0" * 40, git(path, "rev-parse", "HEAD"), "1"]


def test_a_finished_cut_leaves_the_tree_unlocked_and_a_detached_cut_has_no_branch(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    path = repo.parent / "trees" / "D"

    cut(repo, path, branch=None, new_branch=False, detach=True)

    (entry,) = [e for e in worktree_entries(repo) if e.path == path.resolve()]
    assert (entry.branch, entry.locked) == (None, None)
    assert (path / "README.md").exists()


def test_a_cut_that_fails_after_its_add_drops_the_tree_and_raises(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    (repo / ".gitattributes").write_text("README.md filter=boom\n")
    git(repo, "add", ".gitattributes")
    git(repo, "commit", "-q", "-m", "attrs")
    git(repo, "config", "filter.boom.smudge", "exit 1")
    git(repo, "config", "filter.boom.required", "true")
    path = repo.parent / "trees" / "T"

    with pytest.raises(subprocess.CalledProcessError):
        cut(repo, path)

    assert not path.exists()
    assert path.resolve() not in {e.path for e in worktree_entries(repo)}


def test_a_cut_whose_lock_changed_hands_leaves_the_lock_and_raises(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    hook = repo / ".git" / "hooks" / "post-checkout"
    path = repo.parent / "trees" / "T"
    hook.write_text(
        f'#!/bin/sh\ngit worktree unlock "{path}"\ngit worktree lock --reason mine "{path}"\n'
    )
    hook.chmod(0o755)

    with pytest.raises(subprocess.CalledProcessError):
        cut(repo, path)

    (entry,) = [e for e in worktree_entries(repo) if e.path == path.resolve()]
    assert entry.locked == "mine"
