import subprocess
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest
from support.durations import check_budget, cpu_seconds, shared
from support.seeds import VARIANTS, variant_dir

TESTS = Path(__file__).parents[1]
# CPU seconds, each about twice the idle measurement: wall time under a loaded runner proves
# nothing about the build.
BUDGET = {"empty": 2, "full": 8, "overflow": 20}
RECORD_BUDGET = 13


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
    check_budget(variant, seconds, BUDGET[variant])
    assert naming(tmp_path) == []


def test_the_frame_recorder_runs_cold_within_its_budget_and_leaves_no_process(
    recorded_frames: tuple[Path, float, bytes],
) -> None:
    scratch, seconds, stdout = recorded_frames
    assert naming(scratch) == []
    assert list(scratch.iterdir()) == []
    assert stdout
    check_budget("record_frames", seconds, RECORD_BUDGET)
