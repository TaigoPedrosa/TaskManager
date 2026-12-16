"""`meta.config`, driven through the real app, the real CLI and a real `/ws`."""

import hashlib
import shutil
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from support.owned import owned_args
from support.repos import copy_repo
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.config import ConfigStore
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    res = runner.invoke(app, [*owned_args(root, args), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res


@pytest.fixture
def estate(estate_template: Path, tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    copy_repo(tmp_path / "origins" / "core.git", root / "core")
    return root


def subscribe(ws: WebSocketTestSession) -> dict[str, Any]:
    ws.send_json({"type": "subscribe", "id": 1, "watch": [], "windows": {}, "reset": True})
    return ws.receive_json()


def file_hash(root: Path) -> str:
    path = ConfigStore(root).path
    raw = path.read_bytes() if path.exists() else b""
    return hashlib.sha256(raw).hexdigest() if raw else ""


def test_meta_config_is_the_hash_of_the_file_and_a_config_write_sends_a_meta_op_that_moved_it(
    estate: Path,
) -> None:
    tm(estate, "config", "set", "dispatch.slots", "12")
    with TestClient(create_app(estate)) as client, client.websocket_connect("/ws") as ws:
        before = subscribe(ws)["estate"]["meta"]["config"]
        assert before == file_hash(estate) != ""

        tm(estate, "config", "set", "verify_jobs", "3")
        update = ws.receive_json()

    assert update["type"] == "update"
    [meta] = [i["meta"] for i in update["items"] if i["op"] == "meta"]
    assert meta["config"] == file_hash(estate)
    assert meta["config"] != before


def test_two_builds_with_no_config_write_between_them_carry_the_same_meta_config(
    estate: Path,
) -> None:
    tm(estate, "config", "set", "dispatch.slots", "12")
    with TestClient(create_app(estate)) as client:
        first = client.get("/api/estate").json()["meta"]
        second = client.get("/api/estate").json()["meta"]
    assert first["config"] == second["config"] == file_hash(estate)
