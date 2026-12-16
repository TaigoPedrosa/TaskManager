import time

import pytest
from support.polls import short_polls


def test_short_polls_caps_a_sleep_at_the_cap_and_keeps_a_shorter_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []

    short_polls(monkeypatch, sleep=slept.append)
    time.sleep(1.0)
    time.sleep(0.01)

    assert slept == [0.05, 0.01]
