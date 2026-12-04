"""A clock a test moves by hand, so no test sleeps or reads the wall clock."""

import time as real_time
import types
from datetime import UTC, datetime, timedelta
from importlib import import_module

import pytest

START = datetime(2030, 1, 1, tzinfo=UTC)
MONOTONIC_START = 1000.0


class FakeClock:
    def __init__(
        self, start: datetime = START, monkeypatch: pytest.MonkeyPatch | None = None
    ) -> None:
        self._start = start
        self._elapsed = 0.0
        self._monkeypatch = monkeypatch

    def now(self, tz: object = None) -> datetime:
        at = self._start + timedelta(seconds=self._elapsed)
        return at if tz is None else at.astimezone(tz)  # type: ignore[arg-type]

    def monotonic(self) -> float:
        return MONOTONIC_START + self._elapsed

    def advance(self, seconds: float) -> None:
        self._elapsed += seconds

    def into(self, *modules: str) -> FakeClock:
        """Replaces `time` and `datetime` in each named module with this clock's, in that module
        only; a module that imports neither is left as it is."""
        assert self._monkeypatch is not None, "a clock built by hand patches nothing"
        for name in modules:
            module = import_module(name)
            if hasattr(module, "time"):
                self._monkeypatch.setattr(module, "time", self._time())
            if hasattr(module, "datetime"):
                self._monkeypatch.setattr(module, "datetime", self._datetime())
        return self

    def _datetime(self) -> type[datetime]:
        clock = self

        class FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz: object = None) -> FrozenDatetime:  # type: ignore[override]
                at = clock.now(tz)
                return cls(*at.timetuple()[:6], at.microsecond, tzinfo=at.tzinfo)

        return FrozenDatetime

    def _time(self) -> types.SimpleNamespace:
        shim = types.SimpleNamespace(**vars(real_time))
        shim.monotonic = self.monotonic
        shim.time = lambda: self.now().timestamp()
        shim.sleep = self.advance
        return shim


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    return FakeClock(monkeypatch=monkeypatch)
