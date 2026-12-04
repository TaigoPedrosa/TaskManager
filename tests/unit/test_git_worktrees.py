"""Dropping a worktree renames its folder aside before git forgets it, and a reaper deletes it."""

import errno
import os
import subprocess
from pathlib import Path

import pytest
from support.repos import Repo, git

from taskmanager.engine import git as gitops
from taskmanager.engine import reap as reaping
from taskmanager.engine.cuts import CutOwner, cut_alive, cut_reason, parse_cut_reason
from taskmanager.engine.git import drop_worktree, worktree_entries
from taskmanager.engine.reap import is_trash, reap, trash_path

NEVER = CutOwner("lease", "never")


def cut(repo: Path, name: str, *lock: str) -> Path:
    path = repo.parent / "trees" / name
    git(repo, "worktree", "add", "-q", "--no-track", "-b", f"tm/{name}", str(path), "HEAD")
    if lock:
        git(repo, "worktree", "lock", "--reason", *lock, str(path))
    return path


def trash_in(parent: Path) -> list[str]:
    return [p.name for p in parent.iterdir() if is_trash(p.name)]


def admin(repo: Path) -> list[str]:
    folder = repo / ".git" / "worktrees"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


@pytest.fixture(autouse=True)
def reaper_off(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, bool]]:
    spawned: list[tuple[Path, bool]] = []

    def record(parent: Path, rmdir_parent: bool) -> None:
        spawned.append((parent, rmdir_parent))

    monkeypatch.setattr(gitops, "spawn_reaper", record)
    return spawned


class Stop(BaseException):
    pass


@pytest.mark.parametrize("point", ["rename", "unlock", "prune", "reap"])
def test_a_drop_stopped_after_any_step_leaves_no_folder_without_its_registration(
    origin_repo: Repo, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    repo = origin_repo.clone
    path = cut(repo, "t1", "mine")
    owner = CutOwner("lease", "t1")
    git(repo, "worktree", "unlock", str(path))
    git(repo, "worktree", "lock", "--reason", cut_reason(owner), str(path))
    real_rename, real_run = os.rename, gitops._run

    def stopping_rename(src: object, dst: object) -> None:
        real_rename(src, dst)  # type: ignore[arg-type]
        raise Stop

    def stopping_run(repo_: Path, *args: str) -> str:
        out = real_run(repo_, *args)
        if args[:2] == (("worktree", "unlock") if point == "unlock" else ("worktree", "prune")):
            raise Stop
        return out

    if point == "rename":
        monkeypatch.setattr(gitops.os, "rename", stopping_rename)
    elif point in ("unlock", "prune"):
        monkeypatch.setattr(gitops, "_run", stopping_run)
    else:

        def stopping_reaper(parent: Path, rmdir_parent: bool) -> None:
            def onexc(*_: object) -> None:
                raise Stop

            os.chmod(next(p for p in parent.iterdir() if is_trash(p.name)), 0o555)
            try:
                reaping.shutil.rmtree(
                    next(p for p in parent.iterdir() if is_trash(p.name)), onexc=onexc
                )
            finally:
                os.chmod(next(p for p in parent.iterdir() if is_trash(p.name)), 0o755)

        monkeypatch.setattr(gitops, "spawn_reaper", stopping_reaper)
        (path / "f").write_text("x")

    with pytest.raises(Stop):
        drop_worktree(repo, path, keep_work=False, alive=lambda _o: False, own=owner)

    registered = path in [e.path for e in worktree_entries(repo)]
    assert not path.exists() or registered

    monkeypatch.undo()
    monkeypatch.setattr(gitops, "spawn_reaper", lambda parent, rmdir_parent: None)
    drop_worktree(repo, path, keep_work=False, alive=lambda _o: False, own=owner)
    reap(path.parent, rmdir_parent=False)
    assert trash_in(path.parent) == []
    assert admin(repo) == []


def test_a_drop_keeps_a_tree_locked_by_hand_or_by_a_live_cut(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    by_hand = cut(repo, "hand", "mine")
    by_cut = cut(repo, "live", "tm cut lease T")

    assert drop_worktree(repo, by_hand, keep_work=False, alive=lambda _o: True).startswith("kept")
    assert drop_worktree(repo, by_cut, keep_work=False, alive=lambda _o: True).startswith("kept")

    locked = {e.path: e.locked for e in worktree_entries(repo)}
    assert locked[by_hand.resolve()] == "mine"
    assert locked[by_cut.resolve()] == "tm cut lease T"
    assert by_hand.exists() and by_cut.exists()


def test_a_drop_removes_a_tree_cut_by_a_dead_owner_and_one_its_caller_owns(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    dead = cut(repo, "dead", "tm cut lease gone")
    mine = cut(repo, "mine", "tm cut job J1")

    assert drop_worktree(repo, dead, keep_work=True, alive=lambda _o: False) == "dropped"
    assert (
        drop_worktree(repo, mine, keep_work=False, alive=lambda _o: True, own=CutOwner("job", "J1"))
        == "dropped"
    )

    assert [e.path for e in worktree_entries(repo)] == [repo.resolve()]


def test_a_drop_with_keep_work_keeps_a_tree_with_uncommitted_work(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    dirty, clean = cut(repo, "dirty"), cut(repo, "clean")
    (dirty / "notes.txt").write_text("keep me")

    assert drop_worktree(repo, dirty, keep_work=True, alive=lambda _o: False).startswith("kept")
    assert drop_worktree(repo, clean, keep_work=True, alive=lambda _o: False) == "dropped"

    assert dirty.exists() and not clean.exists()


def test_a_drop_takes_a_folder_git_does_not_list_and_reports_a_missing_one(
    origin_repo: Repo,
) -> None:
    repo = origin_repo.clone
    unlisted = repo.parent / "trees" / "orphan"
    unlisted.mkdir(parents=True)

    assert drop_worktree(repo, unlisted, keep_work=False, alive=lambda _o: False) == "dropped"
    assert drop_worktree(repo, unlisted, keep_work=False, alive=lambda _o: False) == "absent"
    assert len(trash_in(unlisted.parent)) == 1


def test_a_drop_asks_for_the_parent_to_go_with_a_container(
    origin_repo: Repo, reaper_off: list[tuple[Path, bool]]
) -> None:
    repo = origin_repo.clone
    path = cut(repo, "t1")

    drop_worktree(repo, path, keep_work=False, alive=lambda _o: False, rmdir_parent=True)

    assert reaper_off == [(path.parent, True)]


def test_a_reaper_ignores_what_another_reaper_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parent = tmp_path / "trees"
    doomed = trash_path(parent / "t1")
    doomed.mkdir(parents=True)
    real, raised = os.rmdir, []

    def flaky(path: str | os.PathLike[str], **kwargs: int) -> None:
        if Path(path) == parent and not raised:
            raised.append(1)
            raise FileNotFoundError(errno.ENOENT, "gone")
        real(path, **kwargs)

    monkeypatch.setattr(reaping.os, "rmdir", flaky)

    reap(parent, rmdir_parent=True)

    assert raised and trash_in(parent) == []


def test_a_drop_spawns_a_reaper_that_finishes_on_its_own(
    origin_repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = origin_repo.clone
    path = cut(repo, "t1")
    (path / "f").write_text("x")
    spawned: list[subprocess.Popen[bytes]] = []

    def real(parent: Path, rmdir_parent: bool) -> None:
        spawned.append(reaping.spawn_reaper(parent, rmdir_parent))

    monkeypatch.setattr(gitops, "spawn_reaper", real)

    drop_worktree(repo, path, keep_work=False, alive=lambda _o: False)

    assert spawned[0].wait(timeout=5) == 0
    assert trash_in(path.parent) == []


def test_an_owner_reason_reads_back_as_the_owner_it_names(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    for owner in (CutOwner("lease", "abc123"), CutOwner("job", "J-7")):
        assert parse_cut_reason(cut_reason(owner)) == owner
        path = cut(repo, f"o-{owner.kind}", cut_reason(owner))
        entry = next(e for e in worktree_entries(repo) if e.path == path.resolve())
        assert entry.locked is not None and parse_cut_reason(entry.locked) == owner

    for reason in ("initializing", "mine", "", "tm cut lease"):
        assert parse_cut_reason(reason) is None


def test_a_cut_is_alive_while_its_lease_or_running_job_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("taskmanager.engine.cuts.job_process_alive", lambda _id, pid: pid == 7)

    assert cut_alive(CutOwner("lease", "t"), {"t"}, {})
    assert not cut_alive(CutOwner("lease", "t"), {"u"}, {})
    assert cut_alive(CutOwner("job", "j"), set(), {"j": 7})
    assert not cut_alive(CutOwner("job", "j"), set(), {"j": 8})
    assert not cut_alive(CutOwner("job", "j"), set(), {})


def test_a_trash_name_is_selected_by_is_trash_and_nothing_else() -> None:
    p = Path("/x/p")
    first, second = trash_path(p), trash_path(p)

    assert first != second
    assert first.parent == p.parent
    assert is_trash(first.name) and is_trash(second.name)
    assert not any(is_trash(n) for n in ("p", ".p", "p@1", "land"))


def test_worktree_entries_read_the_branch_and_the_lock_reason(origin_repo: Repo) -> None:
    repo = origin_repo.clone
    bare = cut(repo, "bare")
    git(repo, "worktree", "lock", str(bare))

    entries = {e.path: e for e in worktree_entries(repo)}

    assert entries[bare.resolve()].locked == ""
    assert entries[bare.resolve()].branch == "tm/bare"
    assert entries[repo.resolve()].locked is None
