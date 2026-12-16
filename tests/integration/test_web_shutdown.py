"""A build still running on its worker thread when the server stops opens its connections before
the estate is closed, so nothing of the estate stays open."""

import os
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from integration.flow_estate import copied
from integration.test_cli_closes_descriptors import leaving_nothing_open
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub

BOUND = 20


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("web-shutdown", lambda root: None, tmp_path / "estate")


def test_a_build_running_when_the_server_stops_leaves_no_database_open(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = LiveHub._build
    entered = threading.Event()
    release = threading.Event()
    calls: list[int] = []

    def held_build(self: LiveHub, watched: set[str]) -> object:
        calls.append(1)
        if len(calls) > 1:
            entered.set()
            release.wait(BOUND)
        return build(self, watched)

    monkeypatch.setattr(LiveHub, "_build", held_build)
    config = root / ".taskmanager" / "config.yaml"
    config.touch()
    with leaving_nothing_open(root), TestClient(create_app(root)):
        os.utime(config, ns=(1, 1))
        assert entered.wait(BOUND), "no second build started"
        timer = threading.Timer(0.5, release.set)
        timer.start()
    timer.join()
    assert len(calls) == 2
