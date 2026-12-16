import os
import signal
import subprocess
from pathlib import Path

import pytest
from support import seeds

LEAVES_A_PROCESS = """\
import subprocess, sys
root = sys.argv[sys.argv.index("--root") + 1]
subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)", root], start_new_session=True,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print("{}")
"""


def test_a_hung_recorder_ends_at_its_timeout_and_its_stderr_reaches_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "hang.py").write_text(
        "import sys, time\nprint('recorder-stderr-marker', file=sys.stderr, flush=True)\n"
        "time.sleep(60)\n"
    )
    monkeypatch.setattr(seeds, "TESTS", tmp_path)
    monkeypatch.setattr(seeds, "RECORDER_TIMEOUT", 1)
    with pytest.raises(subprocess.TimeoutExpired):
        seeds.run_recorder("hang.py", tmp_path)
    assert "recorder-stderr-marker" in capfd.readouterr().err


def test_a_process_left_in_a_builds_scratch_is_named_by_the_no_process_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = tmp_path / "leaky_seed.py"
    script.write_text(LEAVES_A_PROCESS)
    monkeypatch.setattr(seeds, "SEED_SCRIPT", script)
    estate = tmp_path / "estate"
    estate.mkdir()
    seeds.run_seed_estate("empty", estate)
    scratch = Path((tmp_path / "scratch").read_text())
    leaked = seeds.naming(scratch)
    try:
        assert leaked
    finally:
        for pid in Path("/proc").glob("[0-9]*"):
            try:
                if str(scratch) in (pid / "cmdline").read_bytes().decode(errors="replace"):
                    os.kill(int(pid.name), signal.SIGKILL)
            except OSError:
                continue
