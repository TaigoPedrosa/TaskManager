"""One real CLI write at a time against the real app's `/ws`: each reaches a v2 session as the
ops it implies. The app's own timer is parked so a test decides when a build runs."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.testclient import WebSocketTestSession
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.claims import Claims
from taskmanager.web import archived, bodies
from taskmanager.web import live as live_module
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub

runner = CliRunner()


def tm(root: Path, *args: str) -> Any:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Any:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def seed(root: Path) -> None:
    git(root, "init", "--bare", "-b", "main", str(root / "core.git"))
    git(root, "clone", str(root / "core.git"), str(root / "core"))
    work = root / "core"
    git(work, "config", "user.email", "ci@example.com")
    git(work, "config", "user.name", "CI")
    git(work, "commit", "--allow-empty", "-m", "init")
    git(work, "push", "origin", "HEAD:main")
    git(work, "fetch", "origin")
    ok(root, "init")
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for slug in ("a", "b"):
        ok(root, "task", "add", slug, "--plan", "S1-P1", "--slug", slug)
        ok(root, "task", "update", f"S1-P1-{slug}", "--repo", "core")
    ok(root, "config", "set", "repos.core.gates.main.command", "true")


class Live:
    def __init__(
        self,
        root: Path,
        client: TestClient,
        ws: WebSocketTestSession,
        hub: LiveHub,
        refresh: Any,
        failures: list[BaseException],
    ) -> None:
        self.root, self.client, self.ws, self.hub, self._refresh = root, client, ws, hub, refresh
        self.failures = failures
        self.n = 0

    def subscribe(self, reset: bool = False, **frame: Any) -> dict[str, Any]:
        self.n += 1
        self.ws.send_json({"type": "subscribe", "id": self.n, "reset": reset, **frame})
        message: dict[str, Any] = self.ws.receive_json()
        return message

    def settle(self) -> None:
        """A build before the session subscribes: nothing is sent."""
        assert self.client.portal is not None
        self.client.portal.call(self._refresh, self.hub)
        # refresh swallows a failed build and sends nothing: fail here, not in a wait on /ws.
        assert not self.failures, f"estate build raised {self.failures!r}"

    def build(self) -> list[dict[str, Any]]:
        self.settle()
        items: list[dict[str, Any]] = self.ws.receive_json()["items"]
        return items


@pytest.fixture
def live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Live]:
    seed(tmp_path)
    refresh = LiveHub.refresh
    hubs: list[LiveHub] = []
    parked = {"on": False}
    init = LiveHub.__init__
    failures: list[BaseException] = []
    build = LiveHub._build

    def recording(self: LiveHub, watched: set[str]) -> Any:
        try:
            return build(self, watched)
        except BaseException as exc:
            failures.append(exc)
            raise

    def capture(self: LiveHub, *a: Any, **k: Any) -> None:
        init(self, *a, **k)
        hubs.append(self)

    async def gated(self: LiveHub) -> None:
        if not parked["on"]:
            await refresh(self)

    monkeypatch.setattr(LiveHub, "__init__", capture)
    monkeypatch.setattr(LiveHub, "refresh", gated)
    monkeypatch.setattr(LiveHub, "_build", recording)
    with TestClient(create_app(tmp_path)) as client:
        parked["on"] = True
        with client.websocket_connect("/ws") as ws:
            yield Live(tmp_path, client, ws, hubs[0], refresh, failures)


def kinds(items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (i["op"], i.get("kind"), i.get("id")) if i["op"] == "drop" else (i["op"],) for i in items
    ]


def claim(root: Path, node: str, agent: str = "a1") -> None:
    ok(root, "task", "start", node, "--agent", agent, "--session", "s1")


def reach_review(live: Live, node: str) -> None:
    claim(live.root, node)
    live.settle()
    ok(live.root, "task", "complete", node)
    live.settle()
    claim(live.root, node, "rv")
    live.settle()


def test_a_claim_reaches_the_session_as_its_node_and_its_run(live: Live) -> None:
    live.subscribe(reset=True)

    claim(live.root, "S1-P1-a")
    items = live.build()

    assert kinds(items) == [("node",), ("node",), ("node",), ("run",)]
    assert [i["node"]["id"] for i in items[:3]] == ["S1", "S1-P1", "S1-P1-a"]
    # The containers' own status stays READY; their displayed state follows the claimed child.
    assert [i["node"]["state"] for i in items[:3]] == ["IMPLEMENTING"] * 3
    assert items[3]["run"]["node"] == "S1-P1-a"
    assert items[3]["run"]["outcome"] == "running"


def test_a_complete_reaches_the_session_as_its_node_and_its_run(live: Live) -> None:
    live.subscribe(reset=True)
    claim(live.root, "S1-P1-a")
    live.build()

    ok(live.root, "task", "complete", "S1-P1-a")
    items = live.build()

    assert [(i["op"], i.get("node", {}).get("id")) for i in items] == [
        ("node", "S1"),
        ("node", "S1-P1"),
        ("node", "S1-P1-a"),
        ("node", "S1-P1-b"),
        ("run", None),
        ("meta", None),
    ]
    assert {i["node"]["id"]: i["node"]["status"] for i in items if i["op"] == "node"} == {
        "S1": "READY",
        "S1-P1": "READY",
        "S1-P1-a": "IMPLEMENTED",
        "S1-P1-b": "READY",
    }
    assert next(i["run"] for i in items if i["op"] == "run")["end"] is not None


def test_a_config_set_of_dispatch_slots_reaches_the_session_as_a_meta_op(live: Live) -> None:
    live.subscribe(reset=True)

    ok(live.root, "config", "set", "dispatch.slots", "12")
    live.settle()
    frame = live.subscribe()

    assert frame["type"] == "update", f"no update frame before the subscribe's answer: {frame}"
    assert kinds(frame["items"]) == [("meta",)]
    assert frame["items"][0]["meta"]["slots"] == 12


def test_a_decision_add_reaches_the_session_as_its_decision_and_the_meta(live: Live) -> None:
    live.subscribe(reset=True)

    ok(
        live.root,
        "decision",
        "add",
        "Which way?",
        "--option",
        "a|A|first|none",
        "--blocks",
        "S1-P1-b",
    )
    items = live.build()

    assert [(i["op"], i.get("node", {}).get("id")) for i in items] == [
        ("node", "S1"),
        ("node", "S1-P1"),
        ("node", "S1-P1-b"),
        ("decision", None),
        ("meta", None),
    ]
    assert items[3]["decision"]["id"] == "decision-D1"


def test_a_note_add_is_an_event_op_for_the_live_window_only(live: Live) -> None:
    claim(live.root, "S1-P1-a")
    live.settle()
    live.subscribe(
        reset=True,
        windows={
            "timeline": {"to": "2999-01-01T00:00:00+00:00"},
            "item": {"node": "S1-P1-a"},
        },
    )

    ok(live.root, "note", "add", "S1-P1-a", "hello", "--agent", "a1")
    items = live.build()

    assert kinds(items) == [("node",), ("event",)]
    assert items[1]["names"] == ["item"]
    assert items[1]["event"]["node"] == "S1-P1-a"


def test_a_subscribe_that_changes_a_window_yields_a_window_op(live: Live) -> None:
    live.subscribe(reset=True, windows={"timeline": {}})

    update = live.subscribe(windows={"timeline": {"node": "S1-P1-a"}})

    assert update["type"] == "update"
    assert kinds(update["items"]) == [("window",)]
    assert update["items"][0]["name"] == "timeline"
    assert {e["node"] for e in update["items"][0]["events"]} == {"S1-P1-a"}


def test_a_subscribe_that_changes_no_window_yields_no_window_op(live: Live) -> None:
    live.subscribe(reset=True, windows={"timeline": {}})

    update = live.subscribe(windows={"timeline": {}})

    assert update["items"] == []


def test_a_claim_the_cli_undoes_drops_its_run(live: Live, monkeypatch: pytest.MonkeyPatch) -> None:
    git(
        live.root / "core",
        "worktree",
        "add",
        "-q",
        "-b",
        "other",
        str(live.root / ".worktrees" / "core-S1-P1-b"),
        "origin/main",
    )
    live.subscribe(reset=True)
    seen: list[list[dict[str, Any]]] = []
    unclaim = Claims._unclaim

    def observed(self: Claims, original: Any) -> None:
        seen.append(live.build())
        unclaim(self, original)

    monkeypatch.setattr(Claims, "_unclaim", observed)

    res = tm(live.root, "task", "start", "S1-P1-b", "--agent", "a1", "--session", "s1")
    assert "claim of S1-P1-b undone" in res.output, res.output
    undone = live.build()

    started = [i["run"]["id"] for i in seen[0] if i["op"] == "run"]
    assert len(started) == 1
    assert [i for i in undone if i["op"] == "drop"] == [
        {"op": "drop", "kind": "run", "id": started[0]}
    ]


def test_a_finding_reaches_the_watched_node_as_body_ops_and_the_unwatched_one_as_none(
    live: Live,
) -> None:
    reach_review(live, "S1-P1-a")
    reach_review(live, "S1-P1-b")
    live.subscribe(reset=True, watch=["S1-P1-a"])
    args = ("--at", "x.py:f", "--breaks", "it breaks", "--blocking", "--agent", "rv")

    ok(live.root, "finding", "add", "S1-P1-a", *args)
    watched = live.build()
    ok(live.root, "finding", "add", "S1-P1-b", *args)
    unwatched = live.build()

    assert any(i["op"] == "body" and i["id"] == "S1-P1-a" for i in watched)
    assert {i["id"] for i in watched if i["op"] == "body"} == {"S1-P1-a"}
    assert [i for i in unwatched if i["op"] in ("body", "section")] == []


def test_a_section_write_reaches_the_watched_node_as_a_section_op(live: Live) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a"])

    ok(live.root, "section", "set", "S1-P1-a:extra", "hello")
    items = live.build()

    assert [i for i in items if i["op"] == "section"] == [
        {
            "op": "section",
            "id": "S1-P1-a",
            "key": "extra",
            "section": {"header": "## Extra", "content": "hello", "ordinal": 1},
        }
    ]


def test_only_the_watched_nodes_that_changed_are_read_again(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a", "S1-P1-b"])
    read: list[list[str]] = []
    reread = archived.bodies_with_archive

    def spy(view: Any, repos: Any, ids: Any, cold: Any) -> Any:
        read.append(list(ids))
        return reread(view, repos, ids, cold)

    monkeypatch.setattr(live_module, "bodies_with_archive", spy)

    claim(live.root, "S1-P1-b")
    live.build()

    assert read == [["S1-P1-b"]]


def test_a_node_no_session_watches_is_not_refreshed_for_relations(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a"])
    live.subscribe(watch=["S1-P1-b"])
    refreshed: list[list[str]] = []
    relations = bodies.refresh_relations

    def spy(view: Any, data: Any, held: Any) -> Any:
        refreshed.append(sorted(held))
        return relations(view, data, held)

    monkeypatch.setattr(live_module, "refresh_relations", spy)

    claim(live.root, "S1-P1-b")
    live.build()

    assert refreshed == [["S1-P1-b"]]


def test_a_watched_id_no_store_holds_does_not_stop_the_build(live: Live) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a", "nope"])

    claim(live.root, "S1-P1-a")

    items = live.build()

    assert [i["op"] for i in items[:4]] == ["node", "node", "node", "run"]
    assert {i["id"] for i in items if i["op"] == "body"} == {"S1-P1-a"}


def test_a_body_no_session_watches_any_more_is_dropped_by_the_next_build(live: Live) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a"])
    live.subscribe(watch=[])

    claim(live.root, "S1-P1-b")
    live.build()

    assert live.hub._bodies == {}


def test_a_body_a_subscribe_loaded_while_a_build_ran_survives_the_build(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    live.subscribe(reset=True, watch=["S1-P1-a"])
    session = next(iter(live.hub.sessions.values()))
    built = LiveHub._build

    def subscribed_meanwhile(self: LiveHub, watched: set[str]) -> Any:
        result = built(self, watched)
        session.watch = {"S1-P1-a", "S1-P1-b"}
        self._ensure_bodies(session.watch)
        return result

    monkeypatch.setattr(LiveHub, "_build", subscribed_meanwhile)

    claim(live.root, "S1-P1-b")
    items = live.build()

    assert {i["id"] for i in items if i["op"] == "body"} >= {"S1-P1-b"}


def test_a_refresh_with_nothing_written_builds_nothing(
    live: Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    builds: list[set[str]] = []
    built = LiveHub._build

    def counted(self: LiveHub, watched: set[str]) -> Any:
        builds.append(watched)
        return built(self, watched)

    monkeypatch.setattr(LiveHub, "_build", counted)
    live.subscribe(reset=True)

    live.settle()

    assert builds == []


def test_a_build_that_changes_nothing_sends_no_update(live: Live) -> None:
    live.subscribe(reset=True)
    live.hub._last_versions = None

    live.settle()

    answer = live.subscribe()

    assert answer["re"] == live.n


def test_a_spec_archived_through_the_cli_reaches_the_window_under_archive_ids(live: Live) -> None:
    ok(live.root, "spec", "add", "O", "--slug", "OLD", "--no-review", "--no-fix")
    ok(live.root, "plan", "add", "P", "--spec", "OLD", "--slug", "P")
    ok(live.root, "task", "add", "t", "--plan", "OLD-P", "--slug", "t")
    ok(live.root, "task", "abandon", "OLD-P-t", "--note", "finished")
    live.settle()
    window = {"node": "OLD", "subtree": True}
    snapshot = live.subscribe(reset=True, windows={"item": window})
    before = snapshot["windows"]["item"]["events"]
    assert before
    assert {e["id"][0] for e in before} == {"h"}

    ok(live.root, "spec", "archive", "OLD")
    items = live.build()

    sent = [i for i in items if i["op"] == "window"]
    assert [i["name"] for i in sent] == ["item"]
    ids = {e["id"] for e in sent[0]["events"]}
    # A section write keeps its hot row: the archive moves no ledger event for it.
    rekeyed = {e["id"] for e in before if e["cmd"] != "section_set"}
    assert not ids & rekeyed
    assert {e["id"] for e in sent[0]["events"] if e["cmd"] == "task_add"} <= {
        i for i in ids if i[0] == "a"
    }
    fresh = live.subscribe(reset=True, windows={"item": window})["windows"]["item"]
    assert sent[0]["events"] == fresh["events"]
