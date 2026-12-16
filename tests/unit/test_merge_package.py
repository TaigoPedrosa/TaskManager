"""The merge job runner is the package `taskmanager.engine.merge`, and a runner started under its
old module name before an upgrade still counts as alive."""

import importlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from integration.flow_estate import copied, quick_tm  # noqa: F401
from integration.test_cli_lifecycle import build, git, start, tm

from taskmanager.db.utils import job_process_alive


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("cli-lifecycle", build, tmp_path / "estate")


@contextmanager
def runner_under(module: str, job_id: str) -> Iterator[subprocess.Popen[bytes]]:
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", module, "run", job_id],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield child
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=10)


def test_a_merge_job_started_through_the_cli_runs_to_its_end(root: Path) -> None:
    code, claim = start(root, "S1-P1-a")
    assert code == 0, claim
    git(Path(claim["worktree"]), "commit", "-q", "--allow-empty", "-m", "work")
    assert tm(root, "task", "complete", "S1-P1-a").exit_code == 0
    assert start(root, "S1-P1-a")[1]["action"] == "review"
    assert tm(root, "task", "review", "S1-P1-a", "--approve", "--clean").exit_code == 0

    code, claim = start(root, "S1-P1-a")

    assert code == 0 and claim["action"] == "merge", claim
    job_id = claim["job"]
    res = tm(root, "job", "status", job_id, "--wait", "120")
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["state"] != "running"


def test_importing_the_old_runner_package_fails() -> None:
    assert importlib.import_module("taskmanager.engine.merge").MergeJobs
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("taskmanager.engine.landing")


@pytest.mark.parametrize("module", ["taskmanager.engine.merge", "taskmanager.engine.landing"])
def test_a_runner_under_either_module_name_is_alive_and_a_dead_pid_is_not(module: str) -> None:
    with runner_under(module, "J1") as child:
        assert job_process_alive("J1", child.pid)
        assert not job_process_alive("J2", child.pid)
    assert not job_process_alive("J1", child.pid)
    assert not job_process_alive("J1", os.getpid())
