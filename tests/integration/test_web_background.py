import json
import os
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
import uvicorn
from support.clock import FakeClock
from support.descriptors import open_descriptors
from typer.testing import CliRunner

from taskmanager.cli.app import app
from taskmanager.cli.commands import web

runner = CliRunner()
IDLE = "import signal; print('up', flush=True); signal.pause()"


def _tm(root: Path, *args: str) -> Any:
    return runner.invoke(app, [*args, "-C", str(root)])


def _tm_process(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """A separate process, so the server it detaches is reparented and reaped when it stops: a
    child of this process would stay a zombie that `kill(pid, 0)` still finds."""
    return subprocess.run(
        [sys.executable, "-c", "from taskmanager.cli.main import main; main()", *args],
        cwd=root,
        env={k: v for k, v in os.environ.items() if k != "TM_ROOT"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _idle_child(code: str = IDLE) -> subprocess.Popen[str]:
    """A child that prints `up` and then waits for a signal, so the test reads its output to know
    it is ready."""
    child = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "up"
    return child


def _reap(child: subprocess.Popen[str]) -> None:
    child.kill()
    child.wait()
    if child.stdout is not None:
        child.stdout.close()


@pytest.fixture(autouse=True)
def _no_pipe_outlives_its_test() -> Iterator[None]:
    before = open_descriptors()
    yield
    leaked = {
        fd: target
        for fd, target in open_descriptors().items()
        if target.startswith("pipe:") and before.get(fd) != target
    }
    if leaked:
        lines = "\n".join(f"  fd {fd}: {target}" for fd, target in sorted(leaked.items()))
        raise AssertionError(f"pipes left open:\n{lines}")


@pytest.fixture
def web_root(estate: Path) -> Iterator[Path]:
    yield estate
    record = estate / ".taskmanager" / "web.json"
    if record.exists():
        pid = json.loads(record.read_text())["pid"]
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


class StepClock(FakeClock):
    """A clock whose `sleep` moves it, then runs `settle`: the wait for the child's own state
    that a real sleep stood in for."""

    def __init__(self) -> None:
        super().__init__()
        self.settle: Any = None

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)
        if self.settle is not None:
            self.settle()


def _port_in_time_wait() -> int:
    with socket.socket() as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = int(listener.getsockname()[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
            accepted, _ = listener.accept()
            accepted.close()
            client.recv(1)
    return port


def test_bg_serves_detached_and_stop_ends_it(web_root: Path) -> None:
    port = _port_in_time_wait()
    first = _tm_process(web_root, "web", "--bg", "--no-open", "--port", str(port))
    assert first.returncode == 0, first.stdout
    record = json.loads((web_root / ".taskmanager" / "web.json").read_text())
    assert record["url"] == f"http://127.0.0.1:{port}"
    assert record["url"] in first.stdout
    assert f"pid {record['pid']}" in first.stdout
    assert str(web_root / ".taskmanager" / "web.log") in first.stdout
    assert httpx.get(record["url"] + "/", timeout=5).status_code == 200
    assert os.getsid(record["pid"]) == record["pid"]

    again = _tm(web_root, "web", "--bg", "--no-open", "--port", str(port))
    assert again.exit_code == 0, again.output
    assert f"pid {record['pid']}" in again.output
    assert record["url"] in again.output
    assert json.loads((web_root / ".taskmanager" / "web.json").read_text()) == record

    stopped = _tm(web_root, "web", "stop")
    assert stopped.exit_code == 0, stopped.output
    assert str(record["pid"]) in stopped.output
    assert not (web_root / ".taskmanager" / "web.json").exists()
    assert not _alive(record["pid"])


def test_a_record_naming_a_dead_pid_is_no_live_server(web_root: Path) -> None:
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    (web_root / ".taskmanager" / "web.json").write_text(
        json.dumps({"pid": dead.pid, "url": "http://127.0.0.1:1"})
    )

    assert web._live_web_record(web_root) is None


def test_stop_leaves_a_process_that_reused_the_recorded_pid(web_root: Path) -> None:
    other = _idle_child()
    try:
        record_path = web_root / ".taskmanager" / "web.json"
        record_path.write_text(
            json.dumps({"pid": other.pid, "url": "http://127.0.0.1:1", "started": "0"})
        )
        stopped = _tm(web_root, "web", "stop")
        assert stopped.exit_code == 0, stopped.output
        assert "No background web server is running" in stopped.output
        assert other.poll() is None
        assert not record_path.exists()
    finally:
        _reap(other)


def test_bg_refusals_start_nothing(web_root: Path, tmp_path: Path) -> None:
    exposed = _tm(web_root, "web", "--bg", "--host", "0.0.0.0", "--no-open")
    assert exposed.exit_code == 1
    assert "--expose" in exposed.output
    bare = tmp_path / "bare"
    (bare / ".taskmanager").mkdir(parents=True)
    uninitialized = _tm(bare, "web", "--bg", "--no-open")
    assert uninitialized.exit_code == 1
    assert "not initialized" in uninitialized.output
    for root in (web_root, bare):
        assert not (root / ".taskmanager" / "web.json").exists()
        assert not (root / ".taskmanager" / "web.log").exists()


def test_bg_child_that_exits_early_fails_with_the_log_tail(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[subprocess.Popen[bytes]] = []

    class Recording(subprocess.Popen):  # type: ignore[type-arg]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(web.subprocess, "Popen", Recording)
    clock = StepClock()
    clock.settle = lambda: made[0].wait()
    command = [sys.executable, "-c", "print('boom'); raise SystemExit(3)"]
    with pytest.raises(typer.Exit) as exit_info:
        web._start_web_background(web_root, command, clock)
    assert exit_info.value.exit_code == 1
    assert made[0].returncode == 3
    assert "boom" in (web_root / ".taskmanager" / "web.log").read_text()


def test_bg_child_that_is_never_ready_is_stopped_on_the_injected_clock(web_root: Path) -> None:
    command = [sys.executable, "-c", IDLE]
    clock = StepClock()
    start = clock.now()
    with pytest.raises(typer.Exit) as exit_info:
        web._start_web_background(web_root, command, clock)
    assert exit_info.value.exit_code == 1
    assert (clock.now() - start).total_seconds() >= web._WEB_READY_SECONDS


def test_stop_without_a_live_server_removes_a_stale_record(web_root: Path) -> None:
    assert "No background web server is running" in _tm(web_root, "web", "stop").output
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    record = web_root / ".taskmanager" / "web.json"
    record.write_text(json.dumps({"pid": dead.pid, "url": "http://127.0.0.1:1"}))
    result = _tm(web_root, "web", "stop")
    assert result.exit_code == 0
    assert not record.exists()


def test_stop_reports_a_process_that_survives_sigterm(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stubborn = _idle_child(
        "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('up', flush=True); signal.pause()"
    )
    try:
        record = web_root / ".taskmanager" / "web.json"
        record.write_text(json.dumps({"pid": stubborn.pid, "url": "http://127.0.0.1:1"}))
        FakeClock(monkeypatch=monkeypatch).into("taskmanager.cli.commands.web")
        with pytest.raises(typer.Exit) as exit_info:
            web.web_stop(web_root)
        assert exit_info.value.exit_code == 1
        assert record.exists()
    finally:
        _reap(stubborn)


@pytest.mark.parametrize("recorded", ["own", "other"])
def test_foreground_exit_removes_only_its_own_record(
    web_root: Path, monkeypatch: pytest.MonkeyPatch, recorded: str
) -> None:
    record = web_root / ".taskmanager" / "web.json"
    # The fixture SIGKILLs a record's pid that is still alive, so another server's pid is a child
    # of this test and never a neighbouring pid that may belong to an unrelated process.
    other = _idle_child()
    pid = os.getpid() if recorded == "own" else other.pid

    def serve(*args: Any, **kwargs: Any) -> None:
        record.write_text(json.dumps({"pid": pid, "url": "http://other"}))

    monkeypatch.setattr(uvicorn, "run", serve)
    monkeypatch.setattr(web, "_find_available_port", lambda host, port: port)

    try:
        web._run_web_server("127.0.0.1", 6701, False, web_root, False)
    finally:
        _reap(other)

    assert record.exists() is (recorded == "other")
