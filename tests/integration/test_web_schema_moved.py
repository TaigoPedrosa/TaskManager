"""A tm web process whose estate moved to a newer schema answers 503 where a request waits and
stops itself, so the next `tm web --bg` serves the installed tm."""

import gc
import logging
import os
import shutil
import signal
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.seeds import checkpoint
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.schema import STATE_SCHEMA_VERSION
from taskmanager.web.app import create_app
from taskmanager.web.ui import bundle_hash

runner = CliRunner()

RUNNING_TEXT = (
    f"state.db moved to schema {STATE_SCHEMA_VERSION + 1} after this tm process opened it at "
    f"schema {STATE_SCHEMA_VERSION}: restart it with the installed tm"
)


def tm(root: Path, *args: str) -> str:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res.output


@pytest.fixture(scope="module")
def with_decision(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("moved") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    tm(
        root,
        "decision",
        "add",
        "which way?",
        "--slug",
        "way",
        "--option",
        "a|A|first",
        "--option",
        "b|B|second",
    )
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


@pytest.fixture
def estate(with_decision: Path, tmp_path: Path) -> Path:
    copy = tmp_path / "estate"
    shutil.copytree(with_decision, copy, symlinks=True)
    return copy


def move_schema_past(root: Path) -> None:
    with sqlite3.connect(root / ".taskmanager" / "state.db") as conn:
        conn.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION + 1}")


def test_a_write_route_answers_503_with_the_restart_text_and_stops(estate: Path) -> None:
    stopped: list[int] = []
    with TestClient(create_app(estate, stop=lambda: stopped.append(1))) as client:
        decision_id = client.get("/api/decisions").json()["items"][0]["id"]
        move_schema_past(estate)
        before = (estate / ".taskmanager" / "state.db").read_bytes()

        res = client.post(f"/api/decisions/{decision_id}/answer", json={"option": "a"})

        assert res.status_code == 503
        assert res.json() == {"detail": RUNNING_TEXT}
        assert (estate / ".taskmanager" / "state.db").read_bytes() == before
        assert stopped == [1]


def test_a_read_route_answers_503_with_the_restart_text_and_stops(estate: Path) -> None:
    stopped: list[int] = []
    with TestClient(create_app(estate, stop=lambda: stopped.append(1))) as client:
        move_schema_past(estate)

        res = client.get("/api/estate")

        assert res.status_code == 503
        assert res.json() == {"detail": RUNNING_TEXT}
        assert stopped == [1]


def test_a_subscribe_to_a_body_not_yet_loaded_answers_an_error_frame_and_stops(
    estate: Path,
) -> None:
    stopped: list[int] = []
    with (
        TestClient(create_app(estate, stop=lambda: stopped.append(1))) as client,
        client.websocket_connect("/ws") as ws,
    ):
        ws.send_json({"type": "subscribe", "id": 1, "watch": [], "windows": {}, "reset": True})
        assert ws.receive_json()["type"] == "snapshot"
        move_schema_past(estate)

        ws.send_json(
            {"type": "subscribe", "id": 2, "watch": ["decision-way"], "windows": {}, "reset": False}
        )
        answer = ws.receive_json()

        assert answer == {
            "type": "error",
            "re": 2,
            "detail": RUNNING_TEXT,
            "bundle": bundle_hash(),
        }
        assert stopped == [1]


def test_the_default_stop_sends_this_process_sigterm(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr("os.kill", lambda pid, sig: sent.append((pid, sig)))
    with TestClient(create_app(estate)) as client:
        move_schema_past(estate)
        assert client.get("/api/estate").status_code == 503

    assert (os.getpid(), signal.SIGTERM) in sent


def test_the_route_refusal_is_logged_at_error_level(
    estate: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with TestClient(create_app(estate, stop=lambda: None)) as client:
        move_schema_past(estate)
        with caplog.at_level(logging.ERROR, logger="taskmanager.web.app"):
            client.get("/api/estate")

    assert any(RUNNING_TEXT in r.getMessage() for r in caplog.records)
