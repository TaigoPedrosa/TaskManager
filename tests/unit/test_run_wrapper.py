import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from lifecycle_estate import add, attach_landing, make_estate, on_branch, section
from support.closing import closed_with_test
from support.leases import take_lease
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import Lease, Node, NodeVerification
from taskmanager.core.status import Action, JobState, Merge, Outcome, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import gates
from taskmanager.engine.config import ConfigStore, Gate, ProjectConfig, RepoConfig
from taskmanager.engine.verification import VerificationEngine

runner = CliRunner()
# A word with a space in it, so the argv shows the key is split as a shell splits it.
TAG = "tag with space"


def wrapper(tmp_path: Path) -> tuple[str, Path]:
    """A `run_wrapper` value naming a script that logs the argv it was given, one JSON list per
    line, and then runs the command that follows its own two words."""
    log = tmp_path / "argv.log"
    script = tmp_path / "wrap"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        f"with open({str(log)!r}, 'a') as out:\n"
        "    out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "os.execvp(sys.argv[3], sys.argv[3:])\n"
    )
    script.chmod(0o755)
    return shlex.join([str(script), "--tag", TAG]), log


def logged(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def row(command: str) -> NodeVerification:
    return NodeVerification(
        node_id="T",
        verification_type=VerificationType.TEST_COMMAND,
        target_path="row",
        expected_pattern=command,
    )


def stopped(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError, ProcessLookupError:
        return True
    return stat.rsplit(")", 1)[1].split()[0] == "Z"


def gone(pid: int, deadline: float = 20.0) -> bool:
    """Whether `pid` stops within `deadline` seconds; a zombie awaiting its reaper has stopped too.
    The kill signals the group and returns, so the process can outlive the call on a loaded host."""
    end = time.monotonic() + deadline
    while not stopped(pid):
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)
    return True


# Starts a sleep in the command's group, holding none of its pipes, writes its pid, then closes
# its own output so a reader of the pipe sees the end of it while the shell waits on.
HANGS = "sleep 30 >/dev/null 2>&1 & echo $! > {pid}; exec >&- 2>&-; wait"


@pytest.fixture
def hung(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The file a HANGS command writes its sleep's pid to. The first `communicate` given a
    timeout reads the command's output to its end and then times out, so the timeout path runs as
    soon as the sleep has started, and the sleep is stopped at teardown if the kill missed it."""
    pid = tmp_path / "pid"
    real = subprocess.Popen.communicate

    def communicate(
        self: subprocess.Popen[str], input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if timeout is None:
            return real(self, input)
        assert self.stdout is not None
        self.stdout.read()
        raise subprocess.TimeoutExpired(self.args, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)
    yield pid
    if pid.exists():
        with contextlib.suppress(ProcessLookupError):
            os.kill(int(pid.read_text()), signal.SIGKILL)


@pytest.mark.parametrize("wrapped", [True, False])
def test_a_row_runs_as_the_wrapper_then_sh_c_its_command_and_bare_with_no_wrapper(
    estate: Path, tmp_path: Path, wrapped: bool
) -> None:
    value, log = wrapper(tmp_path)
    if wrapped:
        ConfigStore(estate).set("run_wrapper", value)

    result = VerificationEngine(estate).verify_assertion(row("echo ran > ran.txt"), ref="HEAD")

    assert result.passed, result.message
    assert (estate / "ran.txt").read_text() == "ran\n"
    expected = [["--tag", TAG, "sh", "-c", "echo ran > ran.txt"]] if wrapped else []
    assert logged(log) == expected


def test_a_row_past_its_timeout_has_its_whole_group_killed_through_the_wrapper(
    estate: Path, tmp_path: Path, hung: Path
) -> None:
    value, log = wrapper(tmp_path)
    ConfigStore(estate).set("run_wrapper", value)

    result = VerificationEngine(estate).verify_assertion(row(HANGS.format(pid=hung)), ref="HEAD")

    assert result.timed_out
    assert logged(log)[0][:4] == ["--tag", TAG, "sh", "-c"]
    assert gone(int(hung.read_text()))


@pytest.mark.parametrize("wrapped", [True, False])
def test_a_gate_runs_as_the_wrapper_then_sh_c_its_command(tmp_path: Path, wrapped: bool) -> None:
    value, log = wrapper(tmp_path)

    run = gates.run_gate(
        "echo ok", tmp_path, 10, None, wrapper=shlex.split(value) if wrapped else ()
    )

    assert (run.exit_code, run.tail) == (0, "ok\n")
    assert logged(log) == ([["--tag", TAG, "sh", "-c", "echo ok"]] if wrapped else [])


def test_a_gate_past_its_timeout_has_its_whole_group_killed_through_the_wrapper(
    tmp_path: Path, hung: Path
) -> None:
    value, log = wrapper(tmp_path)

    run = gates.run_gate(HANGS.format(pid=hung), tmp_path, 60, None, wrapper=shlex.split(value))

    assert run.exit_code == gates.TIMEOUT_EXIT
    assert logged(log)[0][:4] == ["--tag", TAG, "sh", "-c"]
    assert gone(int(hung.read_text()))


def test_a_landing_runs_its_gate_and_after_land_hook_through_the_estates_wrapper(
    tmp_path: Path,
) -> None:
    value, log = wrapper(tmp_path)
    gate = Gate(command="echo gate", failing_pattern=r"^(FAIL \S+)$", timeout=60)
    config = ProjectConfig(
        run_wrapper=value,
        repos={"api": RepoConfig(push=True, gates={"main": gate}, after_land="echo hook")},
    )
    claims = make_estate(tmp_path, config=config)
    add(
        claims,
        "P",
        NodeKind.PLAN,
        review=True,
        fix=True,
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        review_cycles=1,
    )
    add(claims, "A", parent="P", merge=Merge.PARENT, status=Status.COMPLETED)
    on_branch(claims.root / "api", "tm/P", "feature.py", "x = 1\n")
    landing = attach_landing(claims)
    claimed = claims.start("P", "merger", "s1")
    assert claimed.action == Action.MERGE and claimed.job is not None, claimed.reason

    assert landing.run(claimed.job) == JobState.SUCCEEDED, section(claims, "P", "merge")

    commands = [argv[2:] for argv in logged(log)]
    assert ["sh", "-c", "echo gate"] in commands
    assert commands[-1] == ["sh", "-c", "echo hook"]
    assert all(argv[:2] == ["--tag", TAG] for argv in logged(log))


def held(estate: Path) -> Lease:
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    NodeRepository(db).save_node(
        Node(
            id="T",
            kind=NodeKind.TASK,
            title="T",
            status=Status.IMPLEMENTING,
            claimed_from=Status.READY,
            target_repo="core",
        )
    )
    lease = Lease(
        task_id="T",
        agent_id="a",
        session_id="s",
        branch_name="tm/T",
        ttl_seconds=3600,
        action=Action.IMPLEMENT,
    )
    take_lease(RuntimeRepository(db), lease, [])
    return lease


@pytest.mark.parametrize("wrapped", [True, False])
def test_heartbeat_runs_its_command_argv_after_the_wrapper(
    estate: Path, tmp_path: Path, wrapped: bool
) -> None:
    value, log = wrapper(tmp_path)
    if wrapped:
        ConfigStore(estate).set("run_wrapper", value)
    lease = held(estate)

    done = runner.invoke(
        app,
        ["task", "heartbeat", "T", "--agent", "a", "--token", lease.token, "-C", str(estate)]
        + ["--", "sh", "-c", "exit 4"],
    )

    assert done.exit_code == 4, done.output
    assert logged(log) == ([["--tag", TAG, "sh", "-c", "exit 4"]] if wrapped else [])


def test_the_cli_boots_and_runs_rows_with_every_new_key_set(estate: Path, tmp_path: Path) -> None:
    value, log = wrapper(tmp_path)
    for key, raw in {
        "run_wrapper": value,
        "verify_jobs": "3",
        "verify_budget": "120",
        "repos.core.gates.main.budget": "120",
        "repos.core.gates.main.test_budget": "2.5",
        "repos.core.gates.main.rerun": "scripts/gate --rerun {failing}",
    }.items():
        ConfigStore(estate).set(key, raw)
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    nodes = NodeRepository(db)
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T", target_repo="core"))
    nodes.add_verification(row("true"))

    for args in (
        ("guide", "implement"),
        ("wave", "discover", "--session", "s"),
        ("verify", "run", "T", "--ref", "HEAD"),
    ):
        done = runner.invoke(app, [*args, "-C", str(estate)])
        assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output}"

    assert logged(log) == [["--tag", TAG, "sh", "-c", "true"]]


def test_a_run_wrapper_that_does_not_split_into_words_is_refused(estate: Path) -> None:
    done = runner.invoke(app, ["config", "set", "run_wrapper", "'unclosed", "-C", str(estate)])

    assert done.exit_code == 1
    assert "run_wrapper" in done.output
    assert ConfigStore(estate).resolve("run_wrapper").value == ""
