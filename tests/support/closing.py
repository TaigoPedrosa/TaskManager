"""Closes what a plain helper opened once the test that asked for it ends.

A fixture closes its own object by `yield`; a function that returns the object to its caller
registers it here, and the autouse fixture closes it after the test's own fixtures are torn down.
"""

from collections.abc import Generator
from typing import Protocol

import pytest


class Closable(Protocol):
    def close(self) -> None: ...


_registered: list[Closable] = []


def closed_with_test[C: Closable](obj: C) -> C:
    _registered.append(obj)
    return obj


@pytest.fixture(autouse=True)
def _close_registered() -> Generator[None]:
    # A leftover from a test that died before teardown must not be closed by the next one.
    _registered.clear()
    yield
    failures: list[Exception] = []
    while _registered:
        obj = _registered.pop()
        try:
            obj.close()
        except Exception as error:  # noqa: BLE001 - every registered object gets its close
            failures.append(error)
    if failures:
        raise ExceptionGroup("closing what the test registered", failures)
