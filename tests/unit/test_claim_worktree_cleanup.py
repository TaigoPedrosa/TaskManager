import ctypes
import os
import selectors
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import (  # noqa: F401
    add,
    git,
    make_estate,
    push_main,
    section,
    stored,
    unsynced,
)
from support.owned import tok

from taskmanager.core.status import Action, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.claims.result import ClaimResult
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import GitManager, worktree_entries
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")


def estate(tmp_path: Path) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path)
    add(claims, "T1", files=["src/a.py"])
    return claims, tmp_path / "wt"


def start(claims: Claims, wt: Path) -> ClaimResult:
    return claims.start("T1", "a1", "s1", worktree_dir=wt)


def test_a_directory_git_does_not_register_never_refuses_the_next_claim(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    half = wt / "api-T1"
    (half / "src").mkdir(parents=True)
    (half / "src" / "partial.py").write_text("x")

    claimed = start(claims, wt)

    assert claimed.action == Action.IMPLEMENT
    assert not (half / "src" / "partial.py").exists()
    assert (half / "README.md").exists()
    aside = wt / "api-T1@unregistered-1"
    assert (aside / "src" / "partial.py").read_text() == "x"
    assert f"api: {half} held no git registration; set aside at {aside}" in section(
        claims, "T1", "merge"
    )


def test_a_folder_set_aside_never_blocks_retiring_the_branch_cut_there(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    (wt / "api-T1" / "src").mkdir(parents=True)
    (wt / "api-T1" / "src" / "partial.py").write_text("x")
    start(claims, wt)

    retired, _undo = claims._retire("api", "tm/T1")

    assert retired == "tm/T1@1"
    assert (wt / "api-T1@1" / "README.md").exists()
    assert (wt / "api-T1@unregistered-1" / "src" / "partial.py").exists()


def test_a_second_set_aside_folder_takes_the_next_number(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    (wt / "api-T1@unregistered-1").mkdir(parents=True)
    (wt / "api-T1" / "src").mkdir(parents=True)

    start(claims, wt)

    assert (wt / "api-T1@unregistered-2" / "src").is_dir()


def test_a_registration_whose_directory_is_gone_never_refuses_the_next_claim(
    tmp_path: Path,
) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    stale = tmp_path / "elsewhere"
    subprocess.run(
        ["git", "worktree", "add", "-q", "--no-track", "-b", "tm/T1", str(stale), "HEAD"],
        cwd=repo,
        check=True,
    )
    subprocess.run(["rm", "-rf", str(stale)], check=True)

    claimed = start(claims, wt)

    assert claimed.action == Action.IMPLEMENT
    assert (wt / "api-T1" / "README.md").exists()


def test_a_registered_worktree_with_uncommitted_work_is_never_removed(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    kept = wt / "api-T1"
    GitManager(repo).create_worktree(
        "tm/T1", kept, "HEAD", owner=CutOwner("lease", "T"), sparse=None
    )
    (kept / "work.py").write_text("unsaved")

    claimed = start(claims, wt)

    assert claimed.action == Action.IMPLEMENT
    assert (kept / "work.py").read_text() == "unsaved"


@pytest.mark.parametrize("successor", [False, True])
def test_a_start_that_finishes_after_its_claim_was_released_leaves_no_lease_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, successor: bool
) -> None:
    claims, wt = estate(tmp_path)
    checked_out, proceed = threading.Event(), threading.Event()
    real = GitManager.create_worktree

    def slow(self: GitManager, branch: str, path: Path, base: str = "HEAD", **kw: Any) -> Path:
        made = real(self, branch, path, base, **kw)
        checked_out.set()
        assert proceed.wait(10), "the test never let the checkout finish"
        return made

    monkeypatch.setattr(GitManager, "create_worktree", slow)
    result: list[object] = []
    late = threading.Thread(
        target=lambda: result.append(claims.start("T1", "a1", "s1", worktree_dir=wt))
    )
    late.start()
    assert checked_out.wait(10), "the start never reached its checkout"
    claims.release("T1", token=tok(claims, "T1"))
    if successor:
        monkeypatch.setattr(GitManager, "create_worktree", real)
        assert claims.start("T1", "a2", "s2", worktree_dir=wt).action == Action.IMPLEMENT
    proceed.set()
    late.join(10)
    assert not late.is_alive()

    (started,) = result
    assert started.action == Action.BLOCKED  # type: ignore[attr-defined]
    lease = claims.runtime.get_lease("T1")
    assert (lease.agent_id if lease else None) == ("a2" if successor else None)


def test_a_late_implement_start_leaves_a_branch_that_already_holds_a_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, wt = estate(tmp_path)
    repo = claims.root / "api"
    checked_out, proceed = threading.Event(), threading.Event()
    real = GitManager.create_worktree

    def slow(self: GitManager, branch: str, path: Path, base: str = "HEAD", **kw: Any) -> Path:
        made = real(self, branch, path, base, **kw)
        (made / "work.py").write_text("committed")
        for cmd in (["add", "work.py"], ["commit", "-q", "-m", "work"]):
            subprocess.run(["git", *cmd], cwd=made, check=True)
        checked_out.set()
        assert proceed.wait(10), "the test never let the checkout finish"
        return made

    monkeypatch.setattr(GitManager, "create_worktree", slow)
    result: list[object] = []
    late = threading.Thread(
        target=lambda: result.append(claims.start("T1", "a1", "s1", worktree_dir=wt))
    )
    late.start()
    assert checked_out.wait(10), "the start never reached its checkout"
    claims.release("T1", token=tok(claims, "T1"))
    proceed.set()
    late.join(10)
    assert not late.is_alive()

    (started,) = result
    assert started.action == Action.BLOCKED  # type: ignore[attr-defined]
    shown = subprocess.run(
        ["git", "show", "tm/T1:work.py"], cwd=repo, capture_output=True, text=True, check=True
    )
    assert shown.stdout == "committed"


def entry_at(repo: Path, path: Path) -> object:
    return next((e for e in worktree_entries(repo) if e.path == path.resolve()), None)


def group_members(pgid: int) -> list[int]:
    members = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            stat = Path(f"/proc/{name}/stat").read_text()
        except OSError:
            continue
        if int(stat.rsplit(")", 1)[1].split()[2]) == pgid:
            members.append(int(name))
    return members


def pidfd_open(pid: int) -> int:
    """-1 for a process already gone. Called through libc: CPython builds without the wrapper
    still run on a kernel that has the call (434 on every architecture it exists on)."""
    return int(ctypes.CDLL(None, use_errno=True).syscall(434, pid, 0))


def readable(fd: int, timeout: float) -> bool:
    """Polls through selectors: select.select raises on a descriptor above 1023, which a long
    xdist worker holds."""
    with selectors.DefaultSelector() as selector:
        selector.register(fd, selectors.EVENT_READ)
        return bool(selector.select(timeout))


def wait_for_group(pgid: int) -> None:
    for pid in group_members(pgid):
        fd = pidfd_open(pid)
        if fd < 0:
            continue
        try:
            assert readable(fd, 5), f"process {pid} outlived its group's SIGTERM"
        finally:
            os.close(fd)


KILLED_CUT = """
import sys
from pathlib import Path
from taskmanager.engine.cuts import CutOwner
from taskmanager.engine.git import GitManager
GitManager(Path(sys.argv[1])).create_worktree(
    "tm/T1", Path(sys.argv[2]), "origin/main", owner=CutOwner("lease", "T"), sparse=None
)
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs pidfd_open")
def test_a_cut_killed_mid_checkout_leaves_its_folder_registered_and_the_next_claim_cuts_it_again(
    tmp_path: Path,
) -> None:
    claims, wt = estate(tmp_path)
    api, path = claims.root / "api", wt / "api-T1"
    push_main(api, "a/f", "f\n")
    push_main(api, "zz", "z\n")
    push_main(api, ".gitattributes", "zz filter=block\n")
    git(api, "config", "filter.block.smudge", "chmod 555 a; echo r > $READY; cat $HOLD; cat")
    ready, hold = tmp_path / "ready", tmp_path / "hold"
    os.mkfifo(ready)
    os.mkfifo(hold)
    reader = os.open(ready, os.O_RDONLY | os.O_NONBLOCK)
    child = subprocess.Popen(
        [sys.executable, "-c", KILLED_CUT, str(api), str(path)],
        env={**os.environ, "READY": str(ready), "HOLD": str(hold)},
        start_new_session=True,
    )
    try:
        assert readable(reader, 5), "the checkout never reached its smudge filter"
        os.killpg(child.pid, signal.SIGTERM)
        child.wait(timeout=5)
        wait_for_group(child.pid)
    finally:
        os.close(reader)
        if child.poll() is None:
            os.killpg(child.pid, signal.SIGKILL)
    (path / "a").chmod(0o755)

    killed = entry_at(api, path)
    assert killed is not None and killed.locked == "tm cut lease T"  # type: ignore[attr-defined]

    git(api, "config", "filter.block.smudge", "cat")
    claimed = start(claims, wt)

    assert claimed.action == Action.IMPLEMENT
    assert (path / "a" / "f").read_text() == "f\n"
    assert (path / "zz").read_text() == "z\n"
    cut = entry_at(api, path)
    assert cut is not None and cut.locked is None  # type: ignore[attr-defined]


def test_a_cut_whose_checkout_fails_leaves_nothing_registered_or_on_disk(tmp_path: Path) -> None:
    claims, wt = estate(tmp_path)
    api, path = claims.root / "api", wt / "api-T1"
    push_main(api, ".gitattributes", "README.md filter=boom\n")
    git(api, "config", "filter.boom.smudge", "exit 1")
    git(api, "config", "filter.boom.required", "true")

    with pytest.raises(OperationError, match="claim of T1 undone"):
        start(claims, wt)

    assert not path.exists()
    assert entry_at(api, path) is None


@pytest.mark.parametrize("live", [False, True])
def test_a_cut_path_locked_by_a_live_claim_or_by_hand_refuses_the_claim_naming_the_lock(
    tmp_path: Path, live: bool
) -> None:
    claims, wt = estate(tmp_path)
    add(claims, "T2", files=["src/b.py"])
    api, path = claims.root / "api", wt / "api-T1"
    reason = "by hand"
    if live:
        claims.start("T2", "a2", "s2", worktree_dir=wt)
        lease = claims.runtime.get_lease("T2")
        assert lease is not None
        reason = f"tm cut lease {lease.token}"
    git(api, "worktree", "add", "-q", "--lock", "--reason", reason, "-b", "held", str(path))

    with pytest.raises(OperationError, match=f"{path} is locked: {reason}"):
        start(claims, wt)

    held = entry_at(api, path)
    assert held is not None and held.locked == reason  # type: ignore[attr-defined]


def test_an_undo_after_the_lease_moved_leaves_the_new_claim_as_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, wt = estate(tmp_path)
    real = GitManager.create_worktree

    def replace_then_raise(self: GitManager, *args: object, **kwargs: object) -> Path:
        monkeypatch.setattr(GitManager, "create_worktree", real)
        claims.release("T1", token=tok(claims, "T1"))
        assert claims.start("T1", "a2", "s2", worktree_dir=wt).action == Action.IMPLEMENT
        raise OperationError("cut failed", 409)

    monkeypatch.setattr(GitManager, "create_worktree", replace_then_raise)

    with pytest.raises(OperationError, match="claim of T1 undone"):
        start(claims, wt)

    lease = claims.runtime.get_lease("T1")
    assert lease is not None and lease.agent_id == "a2"
    assert stored(claims, "T1").status == Status.IMPLEMENTING
