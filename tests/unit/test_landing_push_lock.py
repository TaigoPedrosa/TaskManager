import fcntl
import subprocess
import threading
from collections.abc import Callable
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    attach_landing,
    commit,
    git,
    make_estate,
    unsynced,  # noqa: F401
)
from support.clock import FakeClock

from taskmanager.core.models import Job
from taskmanager.core.status import JobKind, Status
from taskmanager.engine import git as gitops
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.merge import MergeJobs
from taskmanager.engine.merge import push as push_module

WAIT = 10

pytestmark = pytest.mark.usefixtures("unsynced")


def setup(tmp_path: Path) -> tuple[Claims, MergeJobs, Path]:
    config = ProjectConfig(
        repos={
            "api": RepoConfig(gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")})
        }
    )
    claims = make_estate(tmp_path, config=config)
    return claims, attach_landing(claims), claims.root / "api"


def job() -> Job:
    return Job(kind=JobKind.MERGE, node_id="T1", repo="api", target="main", step="push")


def feature(repo: Path, name: str, path: str) -> Path:
    tree = repo.parent / name
    git(repo, "worktree", "add", "-q", "-b", name, str(tree), "main")
    commit(tree, path, f"{name}\n", name)
    return tree


def lock_is_held(claims: Claims) -> bool:
    lock = claims.root / ".taskmanager" / "locks" / "push-api-main"
    with lock.open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def status(repo: Path) -> str:
    return git(repo, "status", "--porcelain")


def test_the_lock_is_held_during_a_local_push_and_free_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    real = gitops.push
    held: list[bool] = []

    def push(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        held.append(lock_is_held(claims))
        return real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gitops, "push", push)

    run = landing._publish(job(), tree, None, None)

    assert run.returncode == 0
    assert held == [True]
    assert not lock_is_held(claims)
    assert (repo / "a.txt").read_text() == "f1\n"
    assert status(repo) == ""


def test_the_lock_is_released_when_the_push_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")

    def push(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        raise RuntimeError("boom")

    monkeypatch.setattr(gitops, "push", push)

    with pytest.raises(RuntimeError):
        landing._publish(job(), tree, None, None)

    assert not lock_is_held(claims)


def test_a_push_to_a_remote_takes_no_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    seen: list[bool] = []

    def push(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        seen.append((claims.root / ".taskmanager" / "locks").exists())
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gitops, "push", push)

    landing._publish(job(), tree, "origin", None)

    assert seen == [False]


def test_the_second_of_two_racing_pushes_waits_for_the_first_then_reports_the_target_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claims, landing, repo = setup(tmp_path)
    first, second = feature(repo, "f1", "a.txt"), feature(repo, "f2", "b.txt")
    base = gitops.rev_parse(repo, "main")
    real = gitops.push
    second_started, first_done = threading.Event(), threading.Event()
    second_saw_first_done: list[bool] = []
    results: dict[str, subprocess.CompletedProcess[str]] = {}

    def push(
        worktree: Path, remote: str | None, target: str, lease: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        if worktree == first:
            thread.start()
            assert second_started.wait(WAIT), "the second push never started"
            run = real(worktree, remote, target, lease)
            first_done.set()
            return run
        second_saw_first_done.append(first_done.is_set())
        return real(worktree, remote, target, lease)

    monkeypatch.setattr(gitops, "push", push)

    def land_second() -> None:
        second_started.set()
        results["second"] = landing._publish(job(), second, None, f"refs/heads/main:{base}")

    thread = threading.Thread(target=land_second)
    results["first"] = landing._publish(job(), first, None, f"refs/heads/main:{base}")
    thread.join(WAIT)

    assert not thread.is_alive()
    assert results["first"].returncode == 0
    assert results["second"].returncode != 0
    assert second_saw_first_done == [True]
    assert gitops.rev_parse(repo, "main") == gitops.rev_parse(first, "HEAD")
    assert status(repo) == ""
    assert (repo / "a.txt").read_text() == "f1\n"
    assert not (repo / "b.txt").exists()


def half_apply(repo: Path, tree: Path) -> Callable[..., subprocess.CompletedProcess[str]]:
    """A push that updates the checkout's index and files and then loses the ref."""

    def push(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        git(repo, "read-tree", "-u", "-m", "HEAD", gitops.rev_parse(tree, "HEAD"))
        return subprocess.CompletedProcess([], 1, "", "lost")

    return push


def test_a_push_that_lost_after_changing_the_index_restores_the_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    head = gitops.rev_parse(repo, "HEAD")
    monkeypatch.setattr(gitops, "push", half_apply(repo, tree))

    run = landing._publish(job(), tree, None, None)

    assert run.returncode == 1
    assert status(repo) == ""
    assert gitops.rev_parse(repo, "HEAD") == head
    assert not (repo / "a.txt").exists()


def test_a_checkout_holding_another_change_is_left_untouched_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    (repo / "mine.txt").write_text("mine\n")
    git(repo, "add", "mine.txt")
    notes: list[str] = []
    monkeypatch.setattr(claims, "note", lambda _node, _key, text: notes.append(text))
    monkeypatch.setattr(
        gitops,
        "push",
        lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "refused"),
    )

    landing._publish(job(), tree, None, None)

    assert status(repo) == "A  mine.txt"
    assert len(notes) == 1
    assert "api" in notes[0]
    assert "main" in notes[0]


def test_a_refused_push_into_a_target_nobody_has_checked_out_restores_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    git(repo, "checkout", "-q", "-b", "elsewhere")
    monkeypatch.setattr(
        gitops, "push", lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "refused")
    )

    def restore(*args: object) -> str:
        raise AssertionError(f"restored {args}")

    monkeypatch.setattr(gitops, "restore_if_half_applied", restore)

    assert landing._publish(job(), tree, None, None).returncode == 1


def test_a_waiter_gives_up_on_a_lock_a_hung_push_holds_and_reports_a_failed_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: FakeClock
) -> None:
    clock.into("taskmanager.engine.merge.push")
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    monkeypatch.setattr(push_module, "PUSH_LOCK_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(push_module, "PUSH_LOCK_POLL_SECONDS", 0.01)
    pushed: list[object] = []
    monkeypatch.setattr(gitops, "push", lambda *a, **_k: pushed.append(a))
    lock = claims.root / ".taskmanager" / "locks" / "push-api-main"
    lock.parent.mkdir(parents=True, exist_ok=True)

    with lock.open("a") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        run = landing._publish(job(), tree, None, None)

    assert run.returncode == 1
    assert "waiting for another push into main" in run.stderr
    assert pushed == []


def test_a_failed_worktree_listing_leaves_the_push_result_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    monkeypatch.setattr(
        gitops, "push", lambda *_a, **_k: subprocess.CompletedProcess([], 1, "", "refused")
    )

    def listing(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(128, ["git", "worktree", "list"])

    real_run = subprocess.run
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, *a, **k: (
            listing() if cmd[:3] == ["git", "worktree", "list"] else real_run(cmd, *a, **k)
        ),
    )

    run = landing._publish(job(), tree, None, None)

    assert (run.returncode, run.stderr) == (1, "refused")


def landing_job(claims: Claims, tree: Path, step: str) -> Job:
    add(claims, "T1", status=Status.MERGING, claimed_from=Status.REVIEWED)
    return claims.jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T1",
            repo="api",
            target="main",
            step=step,
            worktree=str(tree),
            result={"base_sha": gitops.rev_parse(claims.root / "api", "main")},
        )
    )


@pytest.mark.parametrize("path", ["_push", "_move_branch"])
def test_a_landing_pushes_into_a_local_target_with_the_lock_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    claims, landing, repo = setup(tmp_path)
    tree = feature(repo, "f1", "a.txt")
    job_ = landing_job(claims, tree, "push")
    held: list[bool] = []

    def push(*_a: object, **_k: object) -> subprocess.CompletedProcess[str]:
        held.append(lock_is_held(claims))
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gitops, "push", push)
    monkeypatch.setattr(landing, "_at_top", lambda _job: path == "_push")

    if path == "_push":
        landing._push(job_)
    else:
        landing._move_branch(job_, tree, "pushed", "merge", "checks")

    assert held == [True]
