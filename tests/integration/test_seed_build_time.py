from pathlib import Path

import pytest
from support.durations import calibration_seconds, check_scaled_budget
from support.seeds import VARIANTS, recording, variant_dir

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


def test_the_shared_frame_recording_stays_within_its_budget_and_leaves_no_process(
    made: Path,
) -> None:
    seconds = float(made.with_suffix(".cpu_seconds").read_text())
    scratch = Path(made.with_suffix(".scratch").read_text())
    assert made.read_text()
    assert made.with_suffix(".left").read_text() == ""
    assert naming(scratch) == []
    check_scaled_budget("record_frames", seconds, RECORD_BUDGET, calibration_seconds())
