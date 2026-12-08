import time

import pytest
from support import durations
from support.durations import calibration_seconds, check_scaled_budget, cpu_seconds

MULTIPLE = 1.0


def spin(seconds: float) -> None:
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


def test_a_build_over_its_budget_passes_on_a_machine_2_5_times_slower_and_fails_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = calibration_seconds()
    with cpu_seconds() as spent:
        spin(2.2 * MULTIPLE * real)
    with pytest.raises(AssertionError, match=r"full took \d+\.\d CPU seconds, over its"):
        check_scaled_budget("full", spent.seconds, MULTIPLE, calibration_seconds())
    monkeypatch.setattr(durations, "_calibration", [2.5 * real])
    check_scaled_budget("full", spent.seconds, MULTIPLE, calibration_seconds())


def test_a_failure_names_the_budget_the_multiple_and_the_calibration() -> None:
    with pytest.raises(
        AssertionError,
        match=r"^full took 9\.0 CPU seconds, over its 5\.0 \(10 calibrations of 0\.50 s\)",
    ):
        check_scaled_budget("full", 9.0, 10, 0.5)


def test_the_calibration_is_measured_once_and_positive() -> None:
    first = calibration_seconds()
    assert first > 0
    assert calibration_seconds() == first
    assert durations._calibration == [first]


def test_the_calibration_charges_the_child_workload_not_just_the_fork() -> None:
    with cpu_seconds() as in_process:
        total = 0
        for i in range(6_000_000):
            total += i * i % 7
    assert calibration_seconds() >= 0.5 * in_process.seconds
