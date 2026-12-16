"""The web's two kinds of write, driven through the real app, the real CLI and a real `/ws`."""

import gc
import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from support.owned import owned_args
from support.proofs import prove_estate
from support.repos import copy_repo
from support.seeds import checkpoint, relocate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    res = runner.invoke(app, [*owned_args(root, args), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res


@pytest.fixture(scope="module")
def seeded(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("flows")
    root = base / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    copy_repo(base / "origins" / "core.git", root / "core")
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "t", "--plan", "S1-P1", "--slug", "t")
    tm(root, "task", "update", "S1-P1-t", "--repo", "core")
    prove_estate(root)
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return base


@pytest.fixture
def estate(seeded: Path, tmp_path: Path) -> Path:
    return relocate(seeded, tmp_path / "flows", str(seeded.resolve())) / "estate"


def subscribe(ws: WebSocketTestSession) -> dict[str, Any]:
    ws.send_json({"type": "subscribe", "id": 1, "watch": [], "windows": {}, "reset": True})
    return ws.receive_json()


def next_update(ws: WebSocketTestSession) -> dict[str, Any]:
    message = ws.receive_json()
    assert message["type"] == "update"
    return message


JSON = {"Content-Type": "application/json"}


def ledger_commands(root: Path, target: str) -> list[str]:
    with DatabaseManager(root / ".taskmanager") as manager:
        conn = sqlite3.connect(manager.ledger_db)
        try:
            rows = conn.execute(
                "SELECT command FROM ledger_events WHERE target_id = ? ORDER BY id", (target,)
            ).fetchall()
        finally:
            conn.close()
    return [r[0] for r in rows]


def test_answering_a_decision_writes_its_ledger_row_and_reaches_the_session_and_a_refusal_sends_nothing(
    estate: Path,
) -> None:
    for slug in ("way", "other"):
        tm(
            estate, "decision", "add", f"Which {slug}?", "--slug", slug,
            "--option", "a|Do X", "--option", "b|Do Y", "--recommend", "a",
        )  # fmt: skip
    with TestClient(create_app(estate)) as client, client.websocket_connect("/ws") as ws:
        snapshot = subscribe(ws)
        assert {d["id"]: d["state"] for d in snapshot["estate"]["decisions"]} == {
            "decision-way": "open",
            "decision-other": "open",
        }

        answered = client.post("/api/decisions/decision-way/answer", json={"option": "b"})
        assert answered.status_code == 200
        items = next_update(ws)["items"]
        refused = client.post("/api/decisions/decision-way/answer", json={"option": "a"})
        client.post("/api/decisions/decision-other/answer", json={"option": "a"})
        after_refusal = next_update(ws)["items"]

    [op] = items
    assert op["op"] == "decision"
    assert (op["decision"]["id"], op["decision"]["state"], op["decision"]["chosen"]) == (
        "decision-way",
        "answered",
        "b",
    )
    assert "decision_answer" in ledger_commands(estate, "decision-way")
    assert refused.status_code == 409
    assert [(i["op"], i["decision"]["id"], i["decision"]["chosen"]) for i in after_refusal] == [
        ("decision", "decision-other", "a")
    ]
    assert ledger_commands(estate, "decision-way").count("decision_answer") == 1


def test_taking_back_a_lease_writes_its_release_and_sends_a_run_and_a_node_op(
    estate: Path,
) -> None:
    tm(estate, "task", "start", "S1-P1-t", "--agent", "a", "--session", "s")
    with TestClient(create_app(estate)) as client, client.websocket_connect("/ws") as ws:
        snapshot = subscribe(ws)
        assert snapshot["estate"]["nodes"]["S1-P1-t"]["status"] == "IMPLEMENTING"
        assert [r["outcome"] for r in snapshot["estate"]["runs"]] == ["running"]

        released = client.delete("/api/nodes/S1-P1-t/lease", headers=JSON)
        # Asserted before the wait: a missing release would leave the socket silent.
        assert "task release" in ledger_commands(estate, "S1-P1-t")
        items = {i["op"]: i[i["op"]] for i in next_update(ws)["items"]}

    assert released.status_code == 200
    assert items["node"]["status"] == "READY"
    assert (items["run"]["node"], items["run"]["outcome"]) == ("S1-P1-t", "release")
