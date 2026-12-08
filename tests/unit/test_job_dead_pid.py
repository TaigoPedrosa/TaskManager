import os
import subprocess
from pathlib import Path

import pytest
from test_gate_attribution import PATTERN, claimed, open_estate

from taskmanager.core.status import JobState, Status
from taskmanager.engine.claims import sweep as sweep_module
from taskmanager.engine.config import Gate


def reaped_pid() -> int:
    child = subprocess.Popen(["true"])
    child.wait()
    return child.pid


@pytest.mark.parametrize(
    ("pid", "swept", "after"),
    [
        (reaped_pid, ["T1"], JobState.EXPIRED),
        (os.getpid, [], JobState.RUNNING),
        (lambda: None, [], JobState.RUNNING),
    ],
    ids=["killed", "alive", "no-pid"],
)
def test_a_running_job_is_expired_before_its_ttl_only_once_its_process_is_gone(
    estate: Path, pid: object, swept: list[str], after: JobState
) -> None:
    claims = open_estate(estate, Gate(command="true", failing_pattern=PATTERN))
    _, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    job = claims.jobs.get(job_id)
    assert job is not None and callable(pid)
    job.pid = pid()
    assert claims.jobs.update(job)

    assert claims.sweep() == swept

    stored = claims.jobs.get(job_id)
    assert stored is not None and stored.state == after
    node = claims.nodes.get_node("T1")
    assert node is not None
    if swept:
        assert (node.status, node.step_failures) == (Status.REVIEWED, 1)
        assert [e for e in claims.ops.ledger_repo.list_events("T1", 50) if "sweep" in e.command]


def test_a_process_this_user_may_not_signal_is_not_taken_for_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(_pid: int, _signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", refused)

    assert not sweep_module._pid_gone(1)


def test_expiring_a_job_another_writer_already_ended_still_frees_its_branch(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = open_estate(estate, Gate(command="true", failing_pattern=PATTERN))
    _, job_id = claimed(claims, "T1", {"feature.py": "x = 1\n"})
    job = claims.jobs.get(job_id)
    assert job is not None
    released: list[str] = []
    monkeypatch.setattr(claims.jobs, "set_state", lambda *_args: False)
    monkeypatch.setattr(
        claims.jobs, "release_branch", lambda _repo, _target, owner: released.append(owner)
    )

    assert sweep_module.expire_jobs(claims.ops, claims.jobs, "T1") == 1

    assert released == [job_id]
