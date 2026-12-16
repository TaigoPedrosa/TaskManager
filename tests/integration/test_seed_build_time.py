from pathlib import Path

import pytest
from support.durations import calibration_seconds, check_scaled_budget
from support.procs import naming
from support.seeds import VARIANTS, recording, variant_dir

# Calibrations (calibration_seconds(), 0.41 CPU seconds here), each about twice the idle cost
# here divided by it: empty 0.53, waitcycle 0.95, released 0.86, full 4.79, overflow 1.73 and record_frames 5.85 CPU seconds.
# The runner spends about 2.3 times the CPU on the same work and scales its calibration alike.
BUDGET = {"empty": 3, "waitcycle": 5, "released": 5, "full": 24, "overflow": 9}
RECORD_BUDGET = 29


@pytest.fixture(params=VARIANTS)
def built(request: pytest.FixtureRequest, seed_cache: Path) -> Path:
    """A fixture, not the test body: the build is charged to setup, where the shared build's
    time is subtracted from the test's own."""
    return variant_dir(request.param, seed_cache)


@pytest.fixture
def made(seed_cache: Path) -> Path:
    return recording("record_frames.py", seed_cache)


def test_a_shared_variant_build_stays_within_its_budget_and_leaves_no_process(
    built: Path,
) -> None:
    variant = built.name
    seconds = float((built / "cpu_seconds").read_text())
    check_scaled_budget(variant, seconds, BUDGET[variant], calibration_seconds())
    assert naming(built) == []
    assert naming(Path((built / "scratch").read_text())) == []


def test_the_shared_frame_recording_stays_within_its_budget_and_leaves_no_process(
    made: Path,
) -> None:
    seconds = float(made.with_suffix(".cpu_seconds").read_text())
    scratch = Path(made.with_suffix(".scratch").read_text())
    assert made.read_text()
    assert made.with_suffix(".left").read_text() == ""
    assert naming(scratch) == []
    check_scaled_budget("record_frames", seconds, RECORD_BUDGET, calibration_seconds())
