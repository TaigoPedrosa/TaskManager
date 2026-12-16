"""`tm task heartbeat --detach -- <command>` runs the command as a job of kind `command`: its runner
renews the step's lease every beat, ends with the command's code, and stops the command once the
claim it started under no longer holds the lease. Beats are driven by the test, never by a sleep."""

import ctypes
import os
import runpy
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import types
import warnings
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import copied, quick_tm  # noqa: F401
from support.closing import closed_with_test
from support.owned import owned_args
from support.polls import short_polls
from support.schemas import (
    NEWER_STEP,
    TAKE_NEWER_STEP,
    before_schema_18,
    before_schema_19,
    before_schema_20,
    before_schema_21,
    migrated_through_every_step,
    pre_registry,
)
from typer.testing import CliRunner

from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.status import Action, JobKind, JobState
from taskmanager.db import connection, state_registry
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import create_container
from taskmanager.engine import command as command_module
from taskmanager.engine.claims import core as claims_core
from taskmanager.engine.claims.core import _stop_process
from taskmanager.engine.command import TOKEN_ENV, CommandJobs
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import OperationError
from taskmanager.engine.selection import blocked_reason_before_condition
from taskmanager.engine.snapshot import node_busy

TASK = "S1-P1-a"
AGENT = "impl"
runner = CliRunner()
# Every wait on a real process below is bounded by this, and fails naming what it waited for.
BOUND_MS = 60_000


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


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("detached-heartbeat", build, tmp_path / "estate")


@pytest.fixture
def step(root: Path) -> dict[str, Any]:
    """The implement claim `AGENT` holds on `TASK`."""
    claim: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", AGENT, "--session", "s").stdout
    )
    assert claim["action"] == "implement", claim
    return claim


def detach(root: Path, token: str, *argv: str) -> Result:
    """`tm task heartbeat --detach`, the claim's flags before `--`, where they are the CLI's."""
    return runner.invoke(
        app,
        ["task", "heartbeat", TASK, "--agent", AGENT, "--token", token, "--detach"]
        + ["-C", str(root), "--", *argv],
    )


def detached(root: Path, token: str, *argv: str) -> str:
    res = detach(root, token, *argv)
    assert res.exit_code == 0, res.output
    return res.stdout.strip()


@pytest.fixture
def unlaunched(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI writes the job and launches no runner: the test runs it in this process."""
    monkeypatch.setattr(CommandJobs, "_launch", lambda self, job, token: None)


def state(root: Path, sql: str, *params: object) -> list[Any]:
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as db:
        rows = db.execute(sql, params).fetchall()
        db.commit()
        return rows


def job_of(root: Path, job_id: str) -> Job:
    job = closed_with_test(create_container(root)).get(JobRepository).get(job_id)
    assert job is not None, job_id
    return job


def status(root: Path, job_id: str, wait: int = 0) -> dict[str, Any]:
    with pytest.MonkeyPatch.context() as polls:
        short_polls(polls)
        doc: dict[str, Any] = yaml.safe_load(
            ok(root, "job", "status", job_id, "--wait", str(wait)).stdout
        )
    return doc


class Command:
    """The command a runner starts: each `wait` is one beat of its loop, running that beat's
    effect and timing out, and the beat that is an exit code ends the command."""

    def __init__(self, beats: list[Any]) -> None:
        self.beats = beats
        self.argv: list[str] = []
        self.kwargs: dict[str, Any] = {}
        self.terminated = False
        self.code: int | None = None

    def __call__(self, argv: list[str], **kwargs: Any) -> Command:
        self.argv, self.kwargs = argv, kwargs
        return self

    def wait(self, timeout: float | None = None) -> int:
        if self.terminated:
            self.code = -15
            return self.code
        beat = self.beats.pop(0)
        if isinstance(beat, int):
            self.code = beat
            return beat
        beat()
        raise subprocess.TimeoutExpired("command", timeout or 0)

    def poll(self) -> int | None:
        return self.code

    def terminate(self) -> None:
        self.terminated = True


def running(monkeypatch: pytest.MonkeyPatch, *beats: Any) -> Command:
    command = Command(list(beats))
    monkeypatch.setattr(
        command_module,
        "subprocess",
        types.SimpleNamespace(
            Popen=command,
            TimeoutExpired=subprocess.TimeoutExpired,
            DEVNULL=subprocess.DEVNULL,
            STDOUT=subprocess.STDOUT,
        ),
    )
    return command


def run(
    root: Path, job_id: str, token: str, sleep: Callable[[float], None] = lambda _seconds: None
) -> JobState:
    return CommandJobs(root, closed_with_test(_claims(root)), sleep=sleep).run(job_id, token)


class Holder:
    """A second connection that holds the write lock of the estate's state database."""

    def __init__(self, root: Path) -> None:
        self.conn = sqlite3.connect(root / ".taskmanager" / "state.db", isolation_level=None)
        self.held = False

    def take(self) -> None:
        self.conn.execute("BEGIN IMMEDIATE")
        self.held = True

    def release(self) -> None:
        if self.held:
            self.conn.execute("ROLLBACK")
            self.held = False

    def lapse_lease(self) -> None:
        old = (datetime.now(tz=UTC) - timedelta(days=1)).isoformat()
        self.conn.execute("UPDATE leases SET last_heartbeat = ?", (old,))
        self.conn.execute("COMMIT")
        self.conn.execute("BEGIN IMMEDIATE")


@pytest.fixture
def holder(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Holder]:
    ConfigStore(root).set("db.busy_timeout", "0")
    monkeypatch.setattr(connection, "PATIENT_TRY", 0)
    monkeypatch.setattr(connection, "_STOP", threading.Event())
    held = Holder(root)
    yield held
    held.release()
    held.conn.close()


def aged(root: Path) -> str:
    """Backdates the lease's and the job's heartbeats by a minute; the old lease beat."""
    old = (datetime.now(tz=UTC) - timedelta(seconds=60)).isoformat()
    state(root, "UPDATE leases SET last_heartbeat = ?", old)
    state(root, "UPDATE jobs SET heartbeat = ?", old)
    return old


@pytest.mark.usefixtures("unlaunched")
def test_a_detached_heartbeat_writes_a_command_job_under_the_step_and_prints_its_id(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    worktree = Path(step["worktree"])
    monkeypatch.chdir(worktree)

    job_id = detached(root, step["token"], "make", "test")

    job = job_of(root, job_id)
    assert job.id.startswith("command-")
    assert (job.kind, job.state, job.node_id, job.step) == (
        JobKind.COMMAND,
        JobState.RUNNING,
        TASK,
        Action.IMPLEMENT,
    )
    assert (job.repo, job.target) == ("core", f"tm/{TASK}")
    assert job.result == {"command": ["make", "test"], "cwd": str(worktree)}
    assert step["token"] not in str(status(root, job_id))
    listed = yaml.safe_load(ok(root, "job", "list", "--node", TASK, "--yaml").stdout)
    assert [(j["id"], j["kind"]) for j in listed] == [(job_id, "command")]


def test_detach_without_a_command_is_refused(root: Path, step: dict[str, Any]) -> None:
    res = detach(root, step["token"])
    assert res.exit_code == 2
    assert "--detach runs the command given after `--`" in " ".join(res.output.split())


def test_a_detached_heartbeat_refuses_a_token_that_holds_no_lease(
    root: Path, step: dict[str, Any]
) -> None:
    res = detach(root, "not-the-claim", "make", "test")
    assert res.exit_code == 1
    assert "another claim holds it now" in " ".join(res.output.split())
    assert state(root, "SELECT id FROM jobs") == []


def test_a_runner_that_cannot_be_launched_fails_its_job_and_the_command(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError("no interpreter")

    monkeypatch.setattr(
        command_module,
        "subprocess",
        types.SimpleNamespace(Popen=refuse, DEVNULL=subprocess.DEVNULL, STDOUT=subprocess.STDOUT),
    )

    res = detach(root, step["token"], "make", "test")

    assert res.exit_code == 1
    assert "could not launch its runner: no interpreter" in " ".join(res.output.split())
    [(job_id, kind, job_state)] = state(root, "SELECT id, kind, state FROM jobs")
    assert (kind, job_state) == ("command", "failed")
    assert job_of(root, job_id).result["error"] == "could not launch its runner: no interpreter"


@pytest.mark.usefixtures("unlaunched")
@pytest.mark.parametrize(("code", "ended"), [(0, JobState.SUCCEEDED), (3, JobState.FAILED)])
def test_the_runner_renews_the_lease_each_beat_and_ends_with_the_commands_code(
    root: Path,
    step: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    ended: JobState,
) -> None:
    ConfigStore(root).set("run_wrapper", "nice -n 5")
    job_id = detached(root, step["token"], "make", "test")
    monkeypatch.setenv(TOKEN_ENV, step["token"])
    beats: list[str] = []
    command = running(monkeypatch, lambda: beats.append(aged(root)), code)

    assert run(root, job_id, step["token"]) == ended

    assert command.argv == ["nice", "-n", "5", "make", "test"]
    assert command.kwargs["cwd"] == os.getcwd()
    assert command.kwargs["stdin"] == subprocess.DEVNULL
    assert TOKEN_ENV not in command.kwargs["env"]
    assert state(root, "SELECT last_heartbeat FROM leases") != [(beats[0],)]
    job = job_of(root, job_id)
    assert (job.state, job.result["exit_code"], job.pid) == (ended, code, os.getpid())
    assert not command.terminated
    assert status(root, job_id)["state"] == ended.value


def release(root: Path) -> None:
    ok(root, "task", "release", TASK)


@pytest.mark.usefixtures("unlaunched")
@pytest.mark.parametrize(
    ("end_of_lease", "why"),
    [
        (release, None),
        (lambda root: state(root, "DELETE FROM leases"), f"No live lease on {TASK}"),
        (
            lambda root: state(root, "UPDATE leases SET token = 'successor'"),
            "another claim holds it now",
        ),
        (
            lambda root: state(
                root, "UPDATE leases SET last_heartbeat = ?", "2026-01-01T00:00:00+00:00"
            ),
            "holds no live lease",
        ),
    ],
)
def test_the_runner_stops_the_command_once_its_claim_no_longer_holds_the_lease(
    root: Path,
    step: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    end_of_lease: Callable[[Path], object],
    why: str | None,
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    command = running(monkeypatch, lambda: aged(root), lambda: end_of_lease(root))

    assert run(root, job_id, step["token"]) == JobState.EXPIRED

    assert command.terminated
    job = job_of(root, job_id)
    assert job.state == JobState.EXPIRED
    if why is None:
        assert "stopped" not in job.result, "the release ended the job, not its runner"
    else:
        assert why in job.result["stopped"]


@pytest.mark.usefixtures("unlaunched")
def test_a_runner_whose_estate_moved_to_a_newer_schema_stops_the_command(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    newer = TAKE_NEWER_STEP
    command = running(monkeypatch, lambda: state(root, newer))

    assert run(root, job_id, step["token"]) == JobState.EXPIRED

    assert command.terminated
    state(root, f"DELETE FROM state_steps_applied WHERE name = '{NEWER_STEP}'")
    assert job_of(root, job_id).state == JobState.RUNNING, "a newer tm's sweep ends it"


@pytest.mark.usefixtures("unlaunched")
@pytest.mark.parametrize("case", ["raised", "held"])
def test_a_beat_that_meets_a_locked_database_is_missed_and_the_command_goes_on(
    root: Path,
    step: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    holder: Holder,
    case: str,
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    get_lease = RuntimeRepository.get_lease
    locked = [True]
    slept: list[float] = []

    def get_lease_once_locked(self: RuntimeRepository, node_id: str) -> object:
        if locked:
            locked.pop()
            raise sqlite3.OperationalError("database is locked")
        return get_lease(self, node_id)

    def lock() -> None:
        if case == "raised":
            monkeypatch.setattr(RuntimeRepository, "get_lease", get_lease_once_locked)
        else:
            holder.take()

    beats = [lock, 0] if case == "raised" else [lock, holder.release, 0]
    command = running(monkeypatch, *beats)

    assert run(root, job_id, step["token"], slept.append) == JobState.SUCCEEDED
    assert not command.terminated
    assert (not locked) if case == "raised" else (not slept)


@pytest.mark.usefixtures("unlaunched")
def test_a_command_end_that_finds_the_write_lock_held_is_recorded_once_it_frees(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    command = running(monkeypatch, holder.take, 0)

    def free(_seconds: float) -> None:
        holder.release()

    assert run(root, job_id, step["token"], free) == JobState.SUCCEEDED

    job = job_of(root, job_id)
    assert (job.state, job.result["exit_code"]) == (JobState.SUCCEEDED, 0)
    assert not command.terminated


@pytest.mark.usefixtures("unlaunched")
def test_a_command_end_whose_lease_lapses_while_it_waits_writes_nothing(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch, holder: Holder
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    running(monkeypatch, holder.take, 3)

    assert run(root, job_id, step["token"], lambda _seconds: holder.lapse_lease()) == (
        JobState.FAILED
    )

    holder.release()
    job = job_of(root, job_id)
    assert job.state == JobState.RUNNING
    assert "exit_code" not in job.result


def test_the_runner_module_turns_sigterm_into_an_exit_that_stops_every_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[object] = []

    def stub(self: CommandJobs, _job_id: str, _token: str) -> JobState:
        seen.append(signal.getsignal(signal.SIGTERM))
        return JobState.SUCCEEDED

    stopped = threading.Event()
    monkeypatch.setattr(connection, "_STOP", stopped)
    monkeypatch.setattr(CommandJobs, "run", stub)
    monkeypatch.setattr(
        command_module.Claims,
        "open",
        lambda _root: types.SimpleNamespace(jobs=None, close=lambda: None),
    )
    previous = signal.getsignal(signal.SIGTERM)
    try:
        command_module.main(["run", "job-1", "--root", str(tmp_path)])
    finally:
        signal.signal(signal.SIGTERM, previous)

    handler = seen[0]
    assert callable(handler)
    with pytest.raises(SystemExit) as exited:
        handler(signal.SIGTERM, None)
    assert exited.value.code == 128 + signal.SIGTERM
    assert stopped.is_set()


@pytest.mark.usefixtures("unlaunched")
def test_a_runner_starts_nothing_once_its_job_ended_or_its_claim_is_gone(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    ended_job = detached(root, step["token"], "make", "test")
    unheld = detached(root, step["token"], "make", "lint")
    command = running(monkeypatch)
    state(root, "UPDATE jobs SET state = 'expired' WHERE id = ?", ended_job)
    state(root, "DELETE FROM leases")

    assert run(root, ended_job, step["token"]) == JobState.EXPIRED
    assert run(root, unheld, step["token"]) == JobState.EXPIRED

    assert command.argv == []
    assert job_of(root, ended_job).pid is None
    assert job_of(root, unheld).result["stopped"] == f"No live lease on {TASK}"
    with pytest.raises(OperationError, match="job 'command-none' not found"):
        run(root, "command-none", step["token"])


@pytest.mark.usefixtures("unlaunched")
def test_a_command_that_cannot_start_fails_its_job(root: Path, step: dict[str, Any]) -> None:
    job_id = detached(root, step["token"], "no-such-command-anywhere")

    assert run(root, job_id, step["token"]) == JobState.FAILED

    assert "could not start the command" in job_of(root, job_id).result["error"]


@pytest.mark.usefixtures("unlaunched")
def test_a_runner_stopped_from_outside_fails_its_job_and_stops_the_command(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = detached(root, step["token"], "make", "test")

    def stopped() -> None:
        raise SystemExit(143)

    command = running(monkeypatch, stopped)

    with pytest.raises(SystemExit):
        run(root, job_id, step["token"])

    assert command.terminated
    job = job_of(root, job_id)
    assert (job.state, job.result["error"]) == (JobState.FAILED, "its runner was stopped")


@pytest.mark.usefixtures("unlaunched")
def test_the_runner_module_runs_a_job_from_its_command_line(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = detached(root, step["token"], "true")
    monkeypatch.setenv(TOKEN_ENV, step["token"])
    monkeypatch.setattr(
        sys, "argv", ["taskmanager.engine.command", "run", job_id, "--root", str(root)]
    )
    sigterm = signal.getsignal(signal.SIGTERM)
    try:
        with warnings.catch_warnings(), pytest.raises(SystemExit) as exited:
            # The module is imported already; running it again as `__main__` is what `-m` does.
            warnings.simplefilter("ignore", RuntimeWarning)
            runpy.run_module("taskmanager.engine.command", run_name="__main__")
    finally:
        signal.signal(signal.SIGTERM, sigterm)

    assert exited.value.code == 0
    assert job_of(root, job_id).state == JobState.SUCCEEDED


@pytest.mark.usefixtures("unlaunched")
def test_the_steps_end_expires_its_command_job_and_stops_its_runner(
    root: Path, step: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    container = closed_with_test(create_container(root))
    runtime, jobs = container.get(RuntimeRepository), container.get(JobRepository)
    assert node_busy(runtime, jobs, TASK)
    stopped: list[Job] = []
    monkeypatch.setattr(claims_core, "_stop_process", stopped.append)

    ok(root, "task", "complete", TASK)

    assert job_of(root, job_id).state == JobState.EXPIRED
    assert [job.id for job in stopped] == [job_id]
    assert not node_busy(runtime, jobs, TASK)


@pytest.mark.usefixtures("unlaunched")
def test_a_running_command_job_counts_as_its_step_and_never_holds_discovery(
    root: Path, step: dict[str, Any]
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    claims = closed_with_test(_claims(root))
    node = claims.node(TASK)
    snap = claims.snapshots.build()

    assert blocked_reason_before_condition(node, snap) == f"held by {AGENT}"
    claim = tm(root, "task", "start", TASK, "--agent", "other", "--session", "s")
    assert claim.exit_code == 3, claim.output
    other: dict[str, Any] = yaml.safe_load(claim.stdout)
    assert (other["action"], other["reason"]) == ("blocked", f"held by {AGENT}")

    state(root, "DELETE FROM leases")
    assert blocked_reason_before_condition(node, claims.snapshots.build()) is None
    assert node_busy(claims.runtime, claims.jobs, TASK), "the command still runs"
    assert job_of(root, job_id).state == JobState.RUNNING


@pytest.mark.usefixtures("unlaunched")
def test_a_sweep_fails_a_command_job_whose_runner_died_and_keeps_the_step(
    root: Path, step: dict[str, Any]
) -> None:
    job_id = detached(root, step["token"], "make", "test")
    dead = subprocess.Popen(["true"])
    dead.wait(timeout=BOUND_MS / 1000)
    state(root, "UPDATE jobs SET pid = ?", dead.pid)

    closed_with_test(_claims(root)).sweep()

    job = job_of(root, job_id)
    assert (job.state, job.result["error"]) == (
        JobState.FAILED,
        "its runner stopped before the command ended",
    )
    assert state(root, "SELECT status FROM nodes WHERE id = ?", TASK) == [("IMPLEMENTING",)]
    assert state(root, "SELECT token FROM leases") == [(step["token"],)]


@contextmanager
def readiness(tmp_path: Path) -> Iterator[tuple[Path, Callable[[], int]]]:
    """A FIFO the command writes its pid to once it runs, and the read of that pid. The test
    holds a writer open too, so the read end reports no hang-up before the command writes."""
    fifo = tmp_path / "ready"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    writer = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)

    def pid() -> int:
        poller = select.poll()
        poller.register(reader, select.POLLIN)
        assert poller.poll(BOUND_MS), "the command never reported that it runs"
        return int(os.read(reader, 64))

    try:
        yield fifo, pid
    finally:
        os.close(reader)
        os.close(writer)


_LIBC = ctypes.CDLL(None, use_errno=True)
# pidfd_open(2), the same number on every Linux architecture; not every Python build has
# `os.pidfd_open`.
_PIDFD_OPEN = 434


def ended(pid: int) -> bool:
    """Whether `pid` exits within the bound, reaped when it is this process's child; a pid
    already reaped has exited. A pidfd is readable once its process exits, child or not."""
    fd = _LIBC.syscall(_PIDFD_OPEN, pid, 0)
    if fd < 0:
        assert ctypes.get_errno() == 3, f"pidfd_open({pid}): errno {ctypes.get_errno()}"
        return True
    try:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        gone = bool(poller.poll(BOUND_MS))
    finally:
        os.close(fd)
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass
    return gone


@pytest.fixture
def runners(root: Path) -> Iterator[None]:
    """Stops every runner a test left running, with its command, however the test ended."""
    yield
    # Read raw: a test can fail with the estate at an older schema, which tm refuses to open.
    for job_id, pid in state(root, "SELECT id, pid FROM jobs"):
        _stop_process(
            Job(id=job_id, kind=JobKind.COMMAND, node_id=TASK, repo="", target="", pid=pid)
        )


def blocking(fifo: Path) -> tuple[str, ...]:
    """A command that reports its pid on `fifo`, then runs until it is stopped."""
    return ("sh", "-c", 'echo $$ > "$1" && exec sleep 600', "sh", str(fifo))


@pytest.mark.usefixtures("runners")
def test_a_detached_command_runs_in_its_own_runner_and_tm_job_reads_its_end_and_log(
    root: Path, step: dict[str, Any]
) -> None:
    job_id = detached(root, step["token"], "sh", "-c", "echo from the command; exit 3")

    done = status(root, job_id, wait=BOUND_MS // 1000)

    assert done["state"] == "failed", done
    assert done["result"]["exit_code"] == 3
    assert "from the command" in ok(root, "job", "log", job_id).stdout


@pytest.mark.usefixtures("runners")
def test_a_release_stops_the_runner_and_its_command(
    root: Path, step: dict[str, Any], tmp_path: Path
) -> None:
    with readiness(tmp_path) as (fifo, pid):
        job_id = detached(root, step["token"], *blocking(fifo))
        command = pid()
        runner_pid = job_of(root, job_id).pid
        assert runner_pid is not None

        release(root)

        assert ended(runner_pid), "the runner outlived the release"
        assert ended(command), "the command outlived the release"
    assert status(root, job_id)["state"] == "expired"


@pytest.mark.usefixtures("runners")
def test_tm_db_migrate_waits_on_a_running_command_job(
    root: Path,
    step: dict[str, Any],
    tmp_path: Path,
) -> None:
    with readiness(tmp_path) as (fifo, pid):
        job_id = detached(root, step["token"], *blocking(fifo))
        command = pid()
        job = job_of(root, job_id)
        assert job.pid is not None
        with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as db:
            pre_registry(db, 17)
            before_schema_21(db)
            before_schema_20(db)
            before_schema_19(db)
            before_schema_18(db)
            db.commit()

        refused = tm(root, "db", "migrate")

        assert refused.exit_code == 1
        assert f"job {job_id} (command of {TASK}, pid {job.pid}) is still running" in " ".join(
            refused.output.split()
        )
        _stop_process(job)
        assert ended(job.pid), "the runner outlived its stop"
        assert ended(command), "the command outlived its runner"

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert "from schema 17;" in migrated
    assert f"Kept the lease of {TASK} ({AGENT})" in migrated


# Schema 16's `jobs`, before the `command` kind and the `failed` state.
_JOBS_V16 = """CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('land', 'sync')),
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'running', 'needs_agent', 'succeeded', 'own_defect', 'condition_unmet', 'expired'
        )
    ),
    step TEXT,
    worktree TEXT,
    pid INTEGER,
    heartbeat TIMESTAMP NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX idx_jobs_node ON jobs(node_id);
"""


def at_schema_16(state_db: Path) -> None:
    """`state_db` as schema 16 wrote it, holding two landing jobs out of id order."""
    with closing(sqlite3.connect(state_db)) as conn:
        pre_registry(conn, 16)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.executescript(
            "DROP TABLE jobs;\n"
            + _JOBS_V16
            + "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat) VALUES "
            + f"('land-b', 'land', '{TASK}', 'core', 'main', 'succeeded', '2026-12-01'), "
            + f"('land-a', 'sync', '{TASK}', 'core', 'main', 'expired', '2026-12-02');\n"
        )


@pytest.mark.usefixtures("unlaunched")
def test_tm_db_migrate_from_schema_16_keeps_every_lease_and_job_and_takes_command_jobs(
    root: Path, step: dict[str, Any]
) -> None:
    state_db = root / ".taskmanager" / "state.db"
    at_schema_16(state_db)
    leases = state(root, "SELECT * FROM leases")
    jobs = state(root, "SELECT rowid, * FROM jobs ORDER BY rowid")

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert "from schema 16;" in migrated
    assert f"Kept the lease of {TASK} ({AGENT})" in migrated
    assert migrated_through_every_step(root / ".taskmanager" / "state.db")
    assert state(root, "SELECT * FROM leases") == [(*lease, None, lease[6]) for lease in leases]
    assert state(root, "SELECT rowid, * FROM jobs ORDER BY rowid") == [
        (*job[:2], "merge" if job[2] == "land" else job[2], *job[3:], None, None, "[]")
        for job in jobs
    ]
    schema = "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'jobs' ORDER BY name"
    with closing(sqlite3.connect(":memory:")) as fresh:
        state_registry.create(fresh)
        assert state(root, schema) == fresh.execute(schema).fetchall()
    job_id = detached(root, step["token"], "make", "test")
    assert job_of(root, job_id).kind == JobKind.COMMAND
