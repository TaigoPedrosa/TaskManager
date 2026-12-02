import subprocess
import sys
from pathlib import Path

from test_landing import TRUE, estate_with, reviewed_task

from taskmanager.core.status import Action, JobState, Status
from taskmanager.engine.claims import Claims


def running_land(tmp_path: Path, pid: int | None) -> tuple[Claims, str]:
    claims, _ = estate_with(tmp_path, TRUE)
    reviewed_task(claims)
    merge = claims.start("T1", "merger", "s1", ttl=3600)
    assert merge.action == Action.MERGE and merge.job is not None
    job = claims.jobs.get(merge.job)
    assert job is not None
    job.pid = pid
    assert claims.jobs.update(job)
    return claims, merge.job


def killed_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    child.kill()
    child.wait()
    return child.pid


def live_pid() -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])


def state(claims: Claims, job_id: str) -> JobState:
    job = claims.jobs.get(job_id)
    assert job is not None
    return job.state


def test_a_running_job_whose_process_was_killed_expires_its_node_before_the_ttl(
    tmp_path: Path,
) -> None:
    claims, job_id = running_land(tmp_path, killed_pid())

    assert claims.sweep() == ["T1"]

    assert state(claims, job_id) == JobState.EXPIRED
    node = claims.node("T1")
    assert (node.status, node.step_failures) == (Status.REVIEWED, 1)
    assert [e.payload for e in claims.ops.ledger_repo.list_events("T1", 50) if "sweep" in e.command]


def test_a_running_job_whose_process_is_alive_is_left_alone(tmp_path: Path) -> None:
    child = live_pid()
    try:
        claims, job_id = running_land(tmp_path, child.pid)
        assert claims.sweep() == []
        assert state(claims, job_id) == JobState.RUNNING
    finally:
        child.kill()
        child.wait()


def test_a_running_job_with_no_pid_is_left_to_the_ttl(tmp_path: Path) -> None:
    claims, job_id = running_land(tmp_path, None)

    assert claims.sweep() == []
    assert state(claims, job_id) == JobState.RUNNING
