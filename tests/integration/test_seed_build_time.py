import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest
from support.seeds import VARIANTS, variant_dir

TESTS = Path(__file__).parents[1]
BUDGET = {"empty": 2, "full": 6, "overflow": 10}
RECORD_BUDGET = 10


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


@pytest.mark.parametrize("variant", VARIANTS)
def test_a_variant_builds_cold_within_its_budget_and_leaves_no_process(
    variant: str, tmp_path: Path
) -> None:
    started = time.monotonic()
    variant_dir(variant, tmp_path)
    elapsed = time.monotonic() - started
    assert elapsed < BUDGET[variant], f"{variant} took {elapsed:.1f}s"
    assert naming(tmp_path) == []


def test_the_frame_recorder_runs_cold_within_its_budget_and_leaves_no_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory(prefix="tm-record-", dir="/dev/shm") as scratch:
        monkeypatch.setenv("TM_SEED_SCRATCH", scratch)
        started = time.monotonic()
        done = subprocess.run(
            [sys.executable, str(TESTS / "web" / "record_frames.py")],
            check=True,
            capture_output=True,
        )
        elapsed = time.monotonic() - started
        assert naming(Path(scratch)) == []
        assert list(Path(scratch).iterdir()) == []
    assert done.stdout
    assert elapsed < RECORD_BUDGET, f"record_frames took {elapsed:.1f}s"
