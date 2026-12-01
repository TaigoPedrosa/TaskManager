"""Integration tests for `GET /api/estate` and `GET /api/events` over the hot and archive stores."""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import Status
from taskmanager.web.app import create_app

from .test_web_archive import Estate

runner = CliRunner()


def tm(root: Path, *args: str) -> None:
    res = runner.invoke(cli_app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output


@pytest.fixture
def estate(tmp_path: Path) -> Estate:
    built = Estate(tmp_path)
    built.spec("LIVE", Status.READY)
    built.completed("LIVE", datetime.now(tz=UTC))
    built.spec("OLD", Status.COMPLETED)
    built.completed("OLD", datetime.now(tz=UTC) - timedelta(days=4))
    tm(tmp_path, "spec", "archive", "OLD")
    return built


@pytest.fixture
def client(estate: Estate) -> TestClient:
    return TestClient(create_app(estate.root))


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
    by_node = {e["node"]: e["id"] for e in events if e["cmd"] == "rollup"}
    assert by_node["LIVE"].startswith("h") and by_node["OLD"].startswith("a")
    hot = client.get("/api/events", params={"id": by_node["LIVE"]}).json()
    cold = client.get("/api/events", params={"id": by_node["OLD"]}).json()
    assert (hot["id"], hot["node"]) == (by_node["LIVE"], "LIVE")
    assert (cold["id"], cold["node"]) == (by_node["OLD"], "OLD")
    assert by_node["LIVE"][1:] == by_node["OLD"][1:]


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
    recent = client.get(
        "/api/events", params={"from": (datetime.now(tz=UTC) - timedelta(days=1)).isoformat()}
    ).json()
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
    tmp_path: Path,
) -> None:
    tm(tmp_path, "init")
    for slug in ("again", "never"):
        tm(
            tmp_path,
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
    first, second = "decision-again", "decision-never"
    tm(
        tmp_path,
        "decision",
        "answer",
        first,
        "--option",
        "a",
        "--rationale",
        "because",
        "--by",
        "ana",
    )
    tm(tmp_path, "decision", "answer", second, "--option", "a")
    client = TestClient(create_app(tmp_path))

    def previous(decision_id: str) -> dict | None:
        found = {d["id"]: d for d in client.get("/api/estate").json()["decisions"]}
        return found[decision_id]["previous"]

    assert previous(first) is None
    tm(tmp_path, "decision", "reopen", first)
    held = previous(first)
    assert held is not None
    assert (held["chosen"], held["rationale"], held["by"], held["text"]) == (
        "a",
        "because",
        "ana",
        "",
    )
    assert held["at"]
    tm(tmp_path, "decision", "answer", first, "--option", "b", "--by", "bia")
    assert previous(first) == held
    assert previous(second) is None


def test_an_answer_event_from_before_the_answer_was_recorded_still_reads_as_previous(
    tmp_path: Path,
) -> None:
    tm(tmp_path, "init")
    tm(tmp_path, "decision", "add", "old", "--slug", "old", "--option", "a|A|x|none")
    tm(tmp_path, "decision", "answer", "decision-old", "--option", "a", "--by", "ana")
    with sqlite3.connect(tmp_path / ".taskmanager" / "audit.db") as conn:
        conn.execute(
            "UPDATE ledger_events SET diff_json = '{}', "
            'payload_json = \'{"option": "a", "effect": "none", "affected": []}\' '
            "WHERE command = 'decision_answer'"
        )
        actor = conn.execute(
            "SELECT actor_id FROM ledger_events WHERE command = 'decision_answer'"
        ).fetchone()[0]
    tm(tmp_path, "decision", "reopen", "decision-old")
    found = {
        d["id"]: d for d in TestClient(create_app(tmp_path)).get("/api/estate").json()["decisions"]
    }
    held = found["decision-old"]["previous"]
    assert (held["chosen"], held["text"], held["rationale"], held["by"]) == ("a", "", "", actor)
    assert held["by"] != ""
    assert held["at"]
