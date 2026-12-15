import shutil
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.clock import START
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import LedgerEvent, Node, NodeRelation
from taskmanager.core.status import Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.web.app import create_app

runner = CliRunner()
DAY = timedelta(days=1)


def tm(root: Path, *args: str) -> None:
    res = runner.invoke(cli_app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output


def add_spec(db: DatabaseManager, spec_id: str, status: Status, completed_at: object) -> None:
    nodes, ledger = NodeRepository(db), LedgerRepository(db)
    parent: str | None = None
    for node_id, kind in (
        (spec_id, NodeKind.SPEC),
        (f"{spec_id}-plan", NodeKind.PLAN),
        (f"{spec_id}-task", NodeKind.TASK),
    ):
        nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=status))
        if parent is not None:
            nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )
        parent = node_id
    ledger.append(
        LedgerEvent(
            timestamp=completed_at,  # type: ignore[arg-type]
            actor_id="tm",
            command="rollup",
            target_id=spec_id,
            payload={"from": "READY", "to": "COMPLETED"},
        )
    )


@pytest.fixture(scope="module")
def stored(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("stores") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    with DatabaseManager(root / ".taskmanager") as db:
        add_spec(db, "LIVE", Status.READY, START)
        add_spec(db, "OLD", Status.COMPLETED, START - 4 * DAY)
    tm(root, "spec", "archive", "OLD")
    for slug in ("again", "never", "old"):
        tm(
            root,
            "decision",
            "add",
            slug,
            "--slug",
            slug,
            "--option",
            "a|A|x|none",
            "--option",
            "b|B|y|none",
        )
    tm(
        root,
        "decision",
        "answer",
        "decision-again",
        "--option",
        "a",
        "--rationale",
        "because",
        "--by",
        "ana",
    )
    tm(root, "decision", "answer", "decision-never", "--option", "a")
    tm(root, "decision", "answer", "decision-old", "--option", "a", "--by", "ana")
    return root


@pytest.fixture
def client(stored: Path, tmp_path: Path) -> Iterator[TestClient]:
    root = tmp_path / "copy"
    shutil.copytree(stored, root, symlinks=True)
    with TestClient(create_app(root)) as running:
        yield running


def test_estate_answers_the_document_over_both_stores(client: TestClient) -> None:
    body = client.get("/api/estate").json()
    assert {"LIVE", "OLD"} <= set(body["nodes"])
    assert body["nodes"]["OLD"]["archived"] is True
    assert body["nodes"]["LIVE"]["archived"] is False
    assert set(body["meta"]) >= {"estate", "now", "wave", "total", "specs", "hash"}


def test_a_hot_and_an_archived_id_with_one_number_answer_different_events(
    client: TestClient,
) -> None:
    events = client.get("/api/events").json()["events"]
    cold = next(e["id"] for e in events if e["cmd"] == "rollup" and e["node"] == "OLD")
    hot = next(e["id"] for e in events if e["cmd"] == "rollup" and e["node"] == "LIVE")
    assert cold.startswith("a") and hot.startswith("h")

    same_number = client.get("/api/events", params={"id": f"h{cold[1:]}"}).json()
    archived = client.get("/api/events", params={"id": cold}).json()
    live = client.get("/api/events", params={"id": hot}).json()
    assert (archived["id"], archived["node"]) == (cold, "OLD")
    assert (live["id"], live["node"]) == (hot, "LIVE")
    assert same_number["id"] == f"h{cold[1:]}"
    assert same_number["node"] != "OLD"


def test_an_unknown_event_id_answers_404(client: TestClient) -> None:
    assert client.get("/api/events", params={"id": "h999999"}).status_code == 404
    assert client.get("/api/events", params={"id": "x1"}).status_code == 404


def test_a_window_answers_events_newest_first_with_a_total(client: TestClient) -> None:
    body = client.get("/api/events").json()
    times = [e["t"] for e in body["events"]]
    assert times == sorted(times, reverse=True)
    assert body["total"] == len(body["events"]) >= 2

    only_old = client.get("/api/events", params={"node": "OLD"}).json()
    assert {e["node"] for e in only_old["events"]} == {"OLD"}
    only_live = client.get("/api/events", params={"specs": "LIVE"}).json()
    assert {e["node"] for e in only_live["events"]} == {"LIVE"}
    recent = client.get("/api/events", params={"from": (START - DAY).isoformat()}).json()
    assert {e["node"] for e in recent["events"]} == {"LIVE"}
    assert client.get("/api/events", params={"types": "steps"}).json()["total"] == 2
    assert client.get("/api/events", params={"types": "notes"}).json()["total"] == 0


@pytest.mark.parametrize(
    "params", [{"from": "yesterday"}, {"to": "nope"}, {"types": "steps,bogus"}]
)
def test_a_malformed_window_parameter_answers_400_with_a_detail(
    client: TestClient, params: dict[str, str]
) -> None:
    response = client.get("/api/events", params=params)
    assert response.status_code == 400
    assert response.json()["detail"]


@pytest.mark.parametrize("path", ["/api/estate", "/api/events"])
def test_both_routes_refuse_a_foreign_origin(client: TestClient, path: str) -> None:
    ok = client.get(path)
    foreign = client.get(path, headers={"Origin": "http://evil.example"})
    assert ok.status_code == 200
    assert foreign.status_code == 403


def test_a_reopened_decision_carries_the_answer_it_held_and_a_fresh_one_carries_none(
    stored: Path, tmp_path: Path
) -> None:
    root = tmp_path / "copy"
    shutil.copytree(stored, root, symlinks=True)
    first, second = "decision-again", "decision-never"

    # One client per read: a CLI write under a running client wakes its live loop, whose build
    # can still be in flight when the app closes.
    def previous(decision_id: str) -> dict | None:
        with TestClient(create_app(root)) as client:
            found = {d["id"]: d for d in client.get("/api/estate").json()["decisions"]}
        return found[decision_id]["previous"]

    assert previous(first) is None
    tm(root, "decision", "reopen", first)
    held = previous(first)
    assert held is not None
    assert (held["chosen"], held["rationale"], held["by"], held["text"]) == (
        "a",
        "because",
        "ana",
        "",
    )
    assert held["at"]
    tm(root, "decision", "answer", first, "--option", "b", "--by", "bia")
    assert previous(first) == held
    assert previous(second) is None


def test_an_answer_event_from_before_the_answer_was_recorded_still_reads_as_previous(
    stored: Path, tmp_path: Path
) -> None:
    root = tmp_path / "copy"
    shutil.copytree(stored, root, symlinks=True)
    conn = sqlite3.connect(root / ".taskmanager" / "audit.db")
    try:
        conn.execute(
            "UPDATE ledger_events SET diff_json = '{}', "
            'payload_json = \'{"option": "a", "effect": "none", "affected": []}\' '
            "WHERE command = 'decision_answer' AND target_id = 'decision-old'"
        )
        conn.commit()
        actor = conn.execute(
            "SELECT actor_id FROM ledger_events "
            "WHERE command = 'decision_answer' AND target_id = 'decision-old'"
        ).fetchone()[0]
    finally:
        conn.close()
    tm(root, "decision", "reopen", "decision-old")
    with TestClient(create_app(root)) as client:
        found = {d["id"]: d for d in client.get("/api/estate").json()["decisions"]}
    held = found["decision-old"]["previous"]
    assert (held["chosen"], held["text"], held["rationale"], held["by"]) == ("a", "", "", actor)
    assert held["by"] != ""
    assert held["at"]
