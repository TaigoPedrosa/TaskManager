import subprocess
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest
from support.durations import calibration_seconds, check_scaled_budget, cpu_seconds, shared
from support.seeds import VARIANTS, variant_dir

TESTS = Path(__file__).parents[1]
# Calibrations (calibration_seconds(), 0.39 CPU seconds here), each about twice the idle cost
# here divided by it: empty 0.99, waitcycle 1.4, full 3.64, overflow 9.37 and record_frames 6.39 CPU seconds.
# The runner spends about 2.3 times the CPU on the same work and scales its calibration alike.
BUDGET = {"empty": 5, "waitcycle": 7, "released": 7, "full": 19, "overflow": 48}
RECORD_BUDGET = 33


def naming(root: Path) -> list[str]:
    """The command lines under /proc that name `root`."""
    found = []
    for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            words = cmdline.read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if str(root) in words:
            found.append(words)
    return found


@pytest.fixture(params=VARIANTS)
def cold_build(request: pytest.FixtureRequest, tmp_path: Path) -> tuple[str, float]:
    with shared(), cpu_seconds() as spent:
        variant_dir(request.param, tmp_path)
    return request.param, spent.seconds


@pytest.fixture
def recorded_frames(monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[Path, float, bytes]]:
    with tempfile.TemporaryDirectory(prefix="tm-record-", dir="/dev/shm") as scratch:
        monkeypatch.setenv("TM_SEED_SCRATCH", scratch)
        with shared(), cpu_seconds() as spent:
            done = subprocess.run(
                [sys.executable, str(TESTS / "web" / "record_frames.py")],
                check=True,
                capture_output=True,
            )
        yield Path(scratch), spent.seconds, done.stdout


def test_a_variant_builds_cold_within_its_budget_and_leaves_no_process(
    cold_build: tuple[str, float], tmp_path: Path
) -> None:
    variant, seconds = cold_build
    check_scaled_budget(variant, seconds, BUDGET[variant], calibration_seconds())
    assert naming(tmp_path) == []


def test_the_frame_recorder_runs_cold_within_its_budget_and_leaves_no_process(
    recorded_frames: tuple[Path, float, bytes],
) -> None:
    scratch, seconds, stdout = recorded_frames
    assert naming(scratch) == []
    assert list(scratch.iterdir()) == []
    assert stdout
    check_scaled_budget("record_frames", seconds, RECORD_BUDGET, calibration_seconds())
