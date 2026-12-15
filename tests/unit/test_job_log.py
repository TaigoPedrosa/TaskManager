from pathlib import Path

from test_gate_attribution import ONE, land, open_estate, runner, scripted, write_script

from taskmanager.cli.main import app
from taskmanager.core.status import JobState
from taskmanager.engine import gates


def log_of(estate: Path, job_id: str, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, ["job", "log", job_id, *args, "-C", str(estate)])
    return result.exit_code, result.output


def test_a_job_s_log_prints_whole_or_one_gate_run_headed_with_its_commit(
    estate: Path, tmp_path: Path
) -> None:
    claims = open_estate(estate, scripted(write_script(tmp_path)))
    job, state = land(claims, "T1", {"red.txt": f"{ONE}\n"})
    assert state == JobState.OWN_DEFECT
    log = claims.root / ".taskmanager" / "jobs" / f"{job.id}.log"
    gates.keep_output(log, "base abc123 (run by another landing, tail only)", "base tail")

    code, whole = log_of(estate, job.id)
    assert code == 0 and whole == log.read_text()
    code, tip = log_of(estate, job.id, "--run", "tip")
    assert code == 0 and tip.startswith("=== gate tip ") and "=== gate base" not in tip
    code, base = log_of(estate, job.id, "--run", "base")
    assert (
        code == 0
        and base == "=== gate base abc123 (run by another landing, tail only) red ===\nbase tail\n"
    )


def test_a_job_log_refuses_an_unknown_job_and_a_run_the_job_lacks(
    estate: Path, tmp_path: Path
) -> None:
    claims = open_estate(estate, scripted(write_script(tmp_path)))
    job, _ = land(claims, "T1", {"red.txt": f"{ONE}\n"})
    log = claims.root / ".taskmanager" / "jobs" / f"{job.id}.log"
    log.write_text(log.read_text().split("=== gate base")[0])

    code, out = log_of(estate, "nope")
    assert code == 1 and "nope" in out
    code, out = log_of(estate, job.id, "--run", "base")
    assert code == 1 and f"job '{job.id}' has no base run" in out and "it has: rerun, tip" in out
    log.unlink()
    assert log_of(estate, job.id) == (0, "")
    code, out = log_of(estate, job.id, "--run", "tip")
    assert code == 1 and "it has: none" in out


def test_a_resumed_job_s_verify_run_prints_the_latest_and_tip_and_base_print_what_they_did(
    estate: Path, tmp_path: Path
) -> None:
    claims = open_estate(estate, scripted(write_script(tmp_path)))
    job, _ = land(claims, "T1", {"red.txt": f"{ONE}\n"})
    log = claims.root / ".taskmanager" / "jobs" / f"{job.id}.log"
    tip = log_of(estate, job.id, "--run", "tip")[1]
    log.write_text(
        f"=== verify aaa red ===\nfirst\n{tip}=== verify bbb green ===\nsecond\nsecond more\n"
    )

    assert log_of(estate, job.id, "--run", "verify") == (
        0,
        "=== verify bbb green ===\nsecond\nsecond more\n",
    )
    assert log_of(estate, job.id, "--run", "tip") == (0, tip)
    code, out = log_of(estate, job.id, "--run", "base")
    assert code == 1 and "it has: tip, verify" in out
