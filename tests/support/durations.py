"""A test's junit time is its own cost: the setup of a session-, package- or module-scoped
fixture, and of a shared build a test waits on, is subtracted from the setup of the test that
first asked for it."""

import resource
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass

import pytest

_state = {"depth": 0, "seconds": 0.0}


@contextmanager
def shared() -> Generator[None]:
    """Time spent here is not charged to the running test. Nested uses count once."""
    outer = _state["depth"] == 0
    _state["depth"] += 1
    started = time.perf_counter()
    try:
        yield
    finally:
        _state["depth"] -= 1
        if outer:
            _state["seconds"] += time.perf_counter() - started


@dataclass
class Cpu:
    seconds: float = 0.0


def _cpu() -> float:
    own, children = (
        resource.getrusage(resource.RUSAGE_SELF),
        resource.getrusage(resource.RUSAGE_CHILDREN),
    )
    return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


@contextmanager
def cpu_seconds() -> Generator[Cpu]:
    """CPU seconds of this process and of the children it reaped inside the block: waiting and
    a loaded machine are not charged, so a budget on it fails only when the work grows."""
    spent = Cpu()
    started = _cpu()
    try:
        yield spent
    finally:
        spent.seconds = _cpu() - started


WORKLOAD = "t = 0\nfor i in range(6_000_000):\n    t += i * i % 7"
_calibration: list[float] = []


def calibration_seconds() -> float:
    """CPU seconds a fixed pure-Python loop costs in a child here, measured once per session: a
    budget that is a multiple of it follows the speed of the machine running the test."""
    if not _calibration:
        with cpu_seconds() as spent:
            subprocess.run([sys.executable, "-c", WORKLOAD], check=True)
        _calibration.append(spent.seconds)
    return _calibration[0]


def check_budget(name: str, seconds: float, budget: float) -> None:
    assert seconds <= budget, f"{name} took {seconds:.1f} CPU seconds, over its {budget}"


def check_scaled_budget(name: str, seconds: float, multiple: float, calibration: float) -> None:
    budget = multiple * calibration
    assert seconds <= budget, (
        f"{name} took {seconds:.1f} CPU seconds, over its {budget:.1f} "
        f"({multiple:g} calibrations of {calibration:.2f} s)"
    )


def _take() -> float:
    seconds, _state["seconds"] = _state["seconds"], 0.0
    return seconds


@pytest.hookimpl(wrapper=True)
def pytest_fixture_setup(
    fixturedef: pytest.FixtureDef[object], request: pytest.FixtureRequest
) -> Generator[None, object, object]:
    if fixturedef.scope == "function":
        return (yield)
    with shared():
        return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None]:
    _take()
    return (yield)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    spent = _take()
    if call.when == "setup":
        report.duration = max(report.duration - spent, 0.0)
    return report
