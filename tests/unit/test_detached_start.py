"""`tm task start --detach` runs the claim in a process of its own and `tm task start-result` reads
what it wrote. A checkout is held without a sleep: the repository's `post-checkout` hook blocks on
a fifo the test opens, and every wait on a real process is bounded and fails naming what it waited
for."""

import json
import os
import select
import signal
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from integration.flow_estate import copied, quick_tm  # noqa: F401
from lifecycle_estate import (
    add,
    git,
    make_estate,
    on_branch,
    unsynced,  # noqa: F401
)
from support.closing import closed_with_test
from support.owned import owned_args
from support.polls import short_polls
from typer.testing import CliRunner

from taskmanager.cli.commands import task_start
from taskmanager.cli.common import _process_start
from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Merge, Outcome, Status
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import create_container

TASK = "S1-P1-a"
AGENT = "impl"
runner = CliRunner()
BOUND_MS = 60_000
BOUND_S = 60


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    ok(root, "task", "update", TASK, "--repo", "core")
    ok(root, "gate", "run", "core", "--spec", "S1")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("detached-start", build, tmp_path / "estate")


class Held:
    """A `post-checkout` hook that says it holds the checkout and stays there until released."""

    def __init__(self, repo: Path, scratch: Path) -> None:
        self.arrived, self.gate = scratch / "arrived", scratch / "gate"
        self.hook = repo / ".git" / "hooks" / "post-checkout"
        os.mkfifo(self.arrived)
        os.mkfifo(self.gate)
        # Opened before the hook exists, so its write never blocks and is never lost.
        self.listening = os.open(self.arrived, os.O_RDONLY | os.O_NONBLOCK)
        # The hook opens the gate for reading and writing, which never blocks, before it says it
        # holds: from then on a write to the gate always finds a reader.
        self.hook.write_text(
            f'#!/bin/sh\nexec 3<>"{self.gate}"\necho held > "{self.arrived}"\nread go <&3\n'
        )
        self.hook.chmod(0o755)

    def wait_for_hook(self) -> None:
        polling = select.poll()
        polling.register(self.listening, select.POLLIN)
        assert polling.poll(BOUND_MS), "the post-checkout hook never held the checkout"

    def release(self) -> None:
        """Lets the hook go, and leaves a hook that has not run yet nothing to hold."""
        self.hook.unlink(missing_ok=True)
        try:
            gate = os.open(self.gate, os.O_WRONLY | os.O_NONBLOCK)
        except OSError:
            # No reader: the hook was killed with its process group, or never started.
            return
        with os.fdopen(gate, "w") as out:
            out.write("go\n")


@contextmanager
def held(repo: Path, scratch: Path) -> Iterator[Held]:
    hold = Held(repo, scratch)
    try:
        yield hold
    finally:
        hold.release()
        os.close(hold.listening)


CALLER = (
    "import sys\n"
    "from taskmanager.cli.main import main\n"
    "try:\n"
    "    main()\n"
    "except SystemExit:\n"
    "    pass\n"
    "sys.stdout.flush()\n"
    "sys.stdin.read()\n"
)


def start_args(root: Path, node: str = TASK) -> list[str]:
    return ["task", "start", node, "--agent", AGENT, "--session", "s", "--json", "--detach"] + [
        "-C",
        str(root),
    ]


def result_path(caller: subprocess.Popen[str]) -> Path:
    assert caller.stdout is not None
    return Path(caller.stdout.readline().strip())


@contextmanager
def calling(root: Path, *args: str) -> Iterator[subprocess.Popen[str]]:
    """A process in a group of its own that runs `tm <args>` and then waits on its stdin, so the
    group is still there to kill after the claim was launched."""
    caller = subprocess.Popen(
        [sys.executable, "-c", CALLER, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        yield caller
    finally:
        if caller.poll() is None:
            os.killpg(caller.pid, signal.SIGKILL)
        caller.wait(timeout=BOUND_S)
        for stream in (caller.stdin, caller.stdout):
            if stream is not None:
                stream.close()


def finished(root: Path, path: Path) -> Result:
    with pytest.MonkeyPatch.context() as polls:
        short_polls(polls)
        return tm(root, "task", "start-result", str(path), "--wait", str(BOUND_S))


def test_a_detached_start_survives_its_callers_process_group(root: Path, tmp_path: Path) -> None:
    with held(root / "core", tmp_path) as hook, calling(root, *start_args(root)) as caller:
        path = result_path(caller)
        hook.wait_for_hook()

        os.killpg(caller.pid, signal.SIGKILL)
        caller.wait(timeout=BOUND_S)
        hook.release()
        res = finished(root, path)

    assert res.exit_code == 0, res.output
    claim = json.loads(res.stdout)
    assert claim["action"] == "implement"
    assert claim["worktree"] and (Path(claim["worktree"]) / ".git").exists()


def test_start_result_waits_until_the_detached_claim_writes_its_result(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)
    path.with_suffix(".pid").write_text(
        json.dumps({"pid": os.getpid(), "started": _process_start(os.getpid())})
    )
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds
        if len(slept) == 2:
            task_start._write_result(path, 3, "blocked: syncing\n", "a warning\n")

    monkeypatch.setattr(task_start.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(task_start.time, "sleep", sleep)

    res = runner.invoke(app, ["task", "start-result", str(path), "--wait", "30", "-C", str(root)])

    assert (res.exit_code, len(slept)) == (3, 2)
    assert "blocked: syncing" in res.stdout and "a warning" in res.stderr


def test_start_result_returns_at_its_deadline_while_the_claim_runs(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)
    path.with_suffix(".pid").write_text(
        json.dumps({"pid": os.getpid(), "started": _process_start(os.getpid())})
    )
    now = [0.0]
    monkeypatch.setattr(task_start.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(task_start.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    res = runner.invoke(app, ["task", "start-result", str(path), "--wait", "2", "-C", str(root)])

    assert res.exit_code == task_start.START_RUNNING
    assert "still running" in res.stderr and str(path) in res.stderr.replace("\n", "")
    assert now[0] == 2.0


def test_start_result_with_no_pid_file_waits_for_the_result(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)
    monkeypatch.setattr(task_start.time, "monotonic", lambda: 0.0)

    res = runner.invoke(app, ["task", "start-result", str(path), "-C", str(root)])

    assert res.exit_code == task_start.START_RUNNING


def test_start_result_refuses_a_path_the_detached_start_did_not_write(root: Path) -> None:
    other = root / "elsewhere.json"
    other.write_text("{}")

    res = runner.invoke(app, ["task", "start-result", str(other), "-C", str(root)])

    assert res.exit_code == 1
    assert "not a result" in res.stderr


def detached(root: Path, node: str = TASK) -> Path:
    launched = runner.invoke(app, start_args(root, node))
    assert launched.exit_code == 0, launched.output
    return Path(launched.stdout.strip())


def test_a_detached_start_that_is_refused_writes_its_reason_and_exit_code(root: Path) -> None:
    path = detached(root, "NOPE")

    res = finished(root, path)

    assert res.exit_code == 1, res.output
    assert "NOPE" in res.stderr.replace("\n", "")
    assert json.loads(path.read_text())["exit"] == 1


def test_a_detached_start_that_tm_blocks_writes_exit_code_3(root: Path) -> None:
    ok(root, "task", "start", TASK, "--agent", "other", "--session", "s")

    res = finished(root, detached(root))

    assert res.exit_code == 3, res.output
    assert json.loads(res.stdout)["action"] == "blocked"


def test_a_claim_run_for_a_result_file_writes_the_claim_and_exit_code_0(root: Path) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)

    res = runner.invoke(
        app,
        ["task", "start", TASK, "--agent", AGENT, "--session", "s", "--json"]
        + ["--result-file", str(path), "-C", str(root)],
    )

    assert res.exit_code == 0 and res.stdout == ""
    written = json.loads(path.read_text())
    assert written["exit"] == 0 and json.loads(written["stdout"])["action"] == "implement"


def test_a_claim_run_for_a_result_file_writes_the_exit_code_it_would_have_exited_with(
    root: Path,
) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)

    res = runner.invoke(
        app,
        ["task", "start", "NOPE", "--agent", AGENT, "--session", "s", "--result-file", str(path)]
        + ["-C", str(root)],
    )

    assert res.exit_code == 0
    written = json.loads(path.read_text())
    assert written["exit"] == 1 and "NOPE" in written["stderr"].replace("\n", "")


def test_a_detached_start_that_throws_writes_its_traceback_and_exit_code_1(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = root / ".taskmanager" / "starts" / "claim.json"
    path.parent.mkdir(parents=True)

    def fail(*args: Any) -> None:
        raise RuntimeError("the claim blew up")

    monkeypatch.setattr(task_start, "_claim", fail)

    res = runner.invoke(
        app,
        ["task", "start", TASK, "--agent", AGENT, "--session", "s", "--result-file", str(path)]
        + ["-C", str(root)],
    )

    assert res.exit_code == 0
    written = json.loads(path.read_text())
    assert written["exit"] == 1 and "RuntimeError: the claim blew up" in written["stderr"]


def test_start_result_reports_a_claim_whose_process_died(root: Path, tmp_path: Path) -> None:
    with held(root / "core", tmp_path) as hook, calling(root, *start_args(root)) as caller:
        path = result_path(caller)
        hook.wait_for_hook()
        pid = json.loads(path.with_suffix(".pid").read_text())["pid"]

        os.kill(pid, signal.SIGKILL)
        res = finished(root, path)
        hook.release()

    assert res.exit_code == task_start.START_DEAD, res.output
    assert "gone" in res.stderr
    assert not path.exists()


def test_a_process_runs_while_it_is_alive_and_has_its_own_start_tick() -> None:
    record = {"pid": os.getpid(), "started": _process_start(os.getpid())}

    assert task_start._runs(record)
    assert not task_start._runs({**record, "started": "0"})


def test_a_process_without_proc_runs_while_kill_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_start, "_pid_alive", lambda pid: True)

    assert task_start._runs({"pid": 2**22 + 1, "started": "1"})


def test_a_process_that_exited_and_was_not_reaped_does_not_run() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    try:
        record = {"pid": child.pid, "started": _process_start(child.pid)}
        assert task_start._runs(record)
        assert child.stdin is not None
        child.stdin.close()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)

        assert not task_start._runs(record)
    finally:
        child.wait(timeout=BOUND_S)


def test_a_process_that_is_gone_does_not_run() -> None:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    started = _process_start(child.pid)
    child.wait(timeout=BOUND_S)

    assert not task_start._runs({"pid": child.pid, "started": started})


def claim_ready(root: Path, node: str) -> object:
    lease = closed_with_test(create_container(root)).get(RuntimeRepository).get_lease(node)
    assert lease is not None, node
    return lease.claim_ready_at


@pytest.mark.usefixtures("unsynced")
def test_a_lease_shows_its_claim_ready_only_once_every_worktree_is_cut(tmp_path: Path) -> None:
    claims = make_estate(tmp_path, repos=("api", "web"))
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.REJECT,
        review_cycles=1,
    )
    add(claims, "A", parent="P", repo="api", merge=Merge.PARENT, status=Status.DONE)
    add(claims, "W", parent="P", repo="web", status=Status.DONE)
    on_branch(claims.root / "api", "tm/P", "p.py", "p = 1\n")
    git(claims.root / "api", "push", "-q", "origin", "tm/P:main")
    claims.nodes.db.close()
    scratch = tmp_path / "hook"
    scratch.mkdir()

    with (
        held(claims.root / "web", scratch) as hook,
        calling(claims.root, *start_args(claims.root, "P")) as caller,
    ):
        path = result_path(caller)
        hook.wait_for_hook()
        assert claim_ready(claims.root, "P") is None

        hook.release()
        res = finished(claims.root, path)

    assert res.exit_code == 0, res.output
    assert claim_ready(claims.root, "P") is not None
    listed = json.loads(ok(claims.root, "run", "list", "--json").stdout)["leases"]
    assert listed[0]["task_id"] == "P" and listed[0]["claim_ready_at"]
