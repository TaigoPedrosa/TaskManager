import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_gate_attribution import PATTERN, land, open_estate

from taskmanager.core.status import JobState
from taskmanager.engine import gates
from taskmanager.engine.config import Gate

LINES = 10_000
PRINTS = f"seq 0 {LINES - 1} | sed 's/^/line /'"


def test_a_red_gate_appends_its_whole_output_under_its_label_and_a_green_one_nothing(
    tmp_path: Path,
) -> None:
    log = tmp_path / "job.log"

    red = gates.run_gate(f"{PRINTS}; exit 1", tmp_path, 60, None, log=log, label="tip abc")
    gates.run_gate(f"{PRINTS}; true", tmp_path, 60, None, log=log, label="base def")

    text = log.read_text()
    assert text.startswith("=== gate tip abc red ===\nline 0\n")
    assert text.count("line 0\n") == 1
    assert f"line {LINES - 1}\n" in text
    assert "base def" not in text
    assert len(red.tail) == gates.TAIL_CHARS


def test_a_gate_that_times_out_keeps_its_whole_output_in_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Expiring(subprocess.Popen[str]):
        def communicate(self, input: Any = None, timeout: float | None = None) -> Any:
            if timeout is not None:
                # Waits for its output to be written, leaving it for the kill and the read.
                os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOWAIT)
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().communicate(input)

    monkeypatch.setattr(gates.subprocess, "Popen", Expiring)
    log = tmp_path / "job.log"

    run = gates.run_gate("echo first", tmp_path, 1, None, log=log, label="tip abc")

    assert run.exit_code == gates.TIMEOUT_EXIT
    assert log.read_text() == "=== gate tip abc red ===\nfirst\n\ntimed out after 1s\n"


def test_a_landing_red_at_tip_and_base_with_no_ids_names_the_job_log_holding_both_runs(
    estate: Path,
) -> None:
    claims = open_estate(estate, Gate(command=f"{PRINTS}; exit 1", failing_pattern=PATTERN))

    job, state = land(claims, "T1", {"feature.py": "x = 1\n"})

    log = claims.root / ".taskmanager" / "jobs" / f"{job.id}.log"
    text = log.read_text()
    assert (state, job.result["reason"]) == (JobState.NEEDS_AGENT, "unattributed")
    assert "=== gate tip " in text and "=== gate base " in text
    assert text.count(f"line {LINES - 1}\n") == 2
    assert len(str(job.result["tip"])) <= gates.TAIL_CHARS
    assert str(log) in str(job.result["detail"])
