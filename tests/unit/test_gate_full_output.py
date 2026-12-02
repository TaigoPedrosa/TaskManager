import sys
from pathlib import Path

from lifecycle_estate import add, attach_landing, make_estate, on_branch
from test_gate_failing_pattern import push_main

from taskmanager.core.status import JobState, Outcome, Status
from taskmanager.engine import gates
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.landing import Landing

LINES = 10_000

SCRIPT = f"""
import sys
for n in range({LINES}):
    print(f"line {{n}}")
sys.exit({{code}})
"""


def land(tmp_path: Path, code: int) -> tuple[Claims, Landing, str, JobState]:
    script = tmp_path / "gate.py"
    script.write_text(SCRIPT.replace("{code}", str(code)))
    gate = Gate(command=f"{sys.executable} {script}", timeout=120)
    claims = make_estate(
        tmp_path, config=ProjectConfig(repos={"api": RepoConfig(push=True, gates={"main": gate})})
    )
    landing = attach_landing(claims)
    api = claims.root / "api"
    push_main(api, "base.txt", "x\n")
    add(claims, "T1", status=Status.REVIEWED, outcome=Outcome.APPROVE, review_cycles=1)
    on_branch(api, "tm/T1", "feature.py", "x = 1\n")
    started = claims.start("T1", "merger", "s1")
    assert started.job is not None, started.reason
    return claims, landing, started.job, landing.run(started.job)


def test_a_red_gate_on_tip_and_base_keeps_every_line_in_the_job_log(tmp_path: Path) -> None:
    claims, _, job_id, state = land(tmp_path, 1)

    log = (claims.root / ".taskmanager" / "jobs" / f"{job_id}.log").read_text()
    job = claims.jobs.get(job_id)
    assert job is not None
    assert state == JobState.NEEDS_AGENT
    assert "=== gate tip " in log
    assert "=== gate base " in log
    assert log.count("line 0\n") == 2
    assert log.count(f"line {LINES - 1}\n") == 2
    assert len(str(job.result["tip"])) <= 4000
    assert str(claims.root / ".taskmanager" / "jobs" / f"{job_id}.log") in str(job.result["detail"])


def test_a_green_gate_leaves_no_output_in_the_job_log(tmp_path: Path) -> None:
    claims, _, job_id, _ = land(tmp_path, 0)

    log = claims.root / ".taskmanager" / "jobs" / f"{job_id}.log"
    assert not log.exists() or "line 0" not in log.read_text()


def test_a_gate_that_times_out_keeps_its_whole_output_in_the_log(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    command = f"{sys.executable} -c \"print('first', flush=True); import time; time.sleep(30)\""

    run = gates.run_gate(command, tmp_path, 1, None, log=log, label="tip abc")

    assert run.exit_code == gates.TIMEOUT_EXIT
    assert log.read_text().startswith("=== gate tip abc red ===\nfirst\n")
    assert "timed out after 1s" in log.read_text()
