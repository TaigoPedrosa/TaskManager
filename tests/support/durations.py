"""A test's junit time is its own cost: the setup of a session-, package- or module-scoped
fixture, and of a shared build a test waits on, is subtracted from the setup of the test that
first asked for it."""

import time
from collections.abc import Generator
from contextlib import contextmanager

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
