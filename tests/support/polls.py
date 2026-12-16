import time
from collections.abc import Callable

import pytest


def short_polls(
    monkeypatch: pytest.MonkeyPatch,
    sleep: Callable[[float], None] = time.sleep,
    cap: float = 0.05,
) -> None:
    """Caps every `time.sleep` of the test at `cap` seconds, so an in-process `--wait` loop that
    sleeps up to a second between polls notices a child's result within `cap`. `sleep` is bound
    when the module is imported, so the replacement never calls itself."""

    def capped(seconds: float) -> None:
        sleep(min(seconds, cap))

    monkeypatch.setattr(time, "sleep", capped)
