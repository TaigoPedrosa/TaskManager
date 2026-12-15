import asyncio
import json
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import LedgerEvent, Node, NodeRelation
from taskmanager.core.status import Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.config import ConfigError, ConfigStore
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web import live
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub
from taskmanager.web.static_export import export_static_html

runner = CliRunner()


def tm(root: Path, *args: str) -> None:
    res = runner.invoke(cli_app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


class Estate:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.db = DatabaseManager(root / ".taskmanager")
        self.nodes = NodeRepository(self.db)
        self.ledger = LedgerRepository(self.db)
        self.hubs: list[LiveHub] = []

    def close(self) -> None:
        for hub in self.hubs:
            hub.close()
        self.db.close()

    def spec(self, spec_id: str, status: Status) -> None:
        parent: str | None = None
        for node_id, kind in (
            (spec_id, NodeKind.SPEC),
            (f"{spec_id}-plan", NodeKind.PLAN),
            (f"{spec_id}-task", NodeKind.TASK),
        ):
            self.nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=status))
            if parent is not None:
                self.nodes.add_relation(
                    NodeRelation(
                        source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                    )
                )
            parent = node_id

    def completed(self, spec_id: str, at: datetime) -> None:
        self.ledger.append(
            LedgerEvent(
                timestamp=at,
                actor_id="tm",
                command="rollup",
                target_id=spec_id,
                payload={"from": "READY", "to": "COMPLETED"},
            )
        )

    def hub(self, clock: Any) -> LiveHub:
        hub = LiveHub(
            snapshots=SnapshotBuilder(
                self.nodes, RuntimeRepository(self.db), JobRepository(self.db)
            ),
            cache=CacheRepository(self.db),
            node_repo=self.nodes,
            job_repo=JobRepository(self.db),
            assets_dir=self.db.taskmanager_dir / "assets",
            condition_ttl=lambda: 300,
            state_db=self.db.state_db,
            cache_db=self.db.cache_db,
            clock=clock,
        )
        hub.open()
        self.hubs.append(hub)
        return hub


@pytest.fixture
def archived(estate: Path) -> Generator[Estate]:
    built = Estate(estate)
    built.spec("OLD", Status.COMPLETED)
    built.completed("OLD", datetime.now(tz=UTC) - timedelta(days=4))
    built.spec("LIVE", Status.READY)
    tm(estate, "spec", "archive", "OLD")
    yield built
    built.close()


@pytest.fixture
def hot(estate: Path) -> Generator[Estate]:
    built = Estate(estate)
    yield built
    built.close()


def _spec_flags(estate_root: Path) -> dict[str, bool]:
    with TestClient(create_app(estate_root)) as client:
        nodes = client.get("/api/estate").json()["nodes"]
    return {i: n["archived"] for i, n in nodes.items() if n["kind"] == "spec"}


def test_api_estate_holds_the_live_and_the_archived_specs(archived: Estate) -> None:
    assert _spec_flags(archived.root) == {"LIVE": False, "OLD": True}


def test_the_web_leaves_a_finished_spec_hot_with_automatic_archival_off(hot: Estate) -> None:
    hot.spec("OLD", Status.COMPLETED)
    hot.completed("OLD", datetime.now(tz=UTC) - timedelta(days=4))
    ConfigStore(hot.root).set("archive.automatically_after_hours", "0")

    with TestClient(create_app(hot.root)) as client:
        nodes = client.get("/api/estate").json()["nodes"]

    assert not nodes["OLD"]["archived"]
    assert hot.nodes.get_node("OLD") is not None


def test_config_refuses_a_negative_archive_window(estate: Path) -> None:
    with pytest.raises(ConfigError, match="archive.automatically_after_hours"):
        ConfigStore(estate).set("archive.automatically_after_hours", "-1")


@pytest.mark.parametrize("path", ["/api/nodes", "/api/statuses", "/api/meta", "/api/waves"])
def test_the_v1_read_endpoints_are_gone(estate: Path, path: str) -> None:
    with TestClient(create_app(estate)) as client:
        assert client.get(path).status_code == 404


def test_ws_snapshot_carries_each_nodes_archived_flag(archived: Estate) -> None:
    with (
        TestClient(create_app(archived.root)) as client,
        client.websocket_connect("/ws") as ws,
    ):
        ws.send_text(json.dumps({"type": "subscribe", "id": 1, "reset": True}))
        message = ws.receive_json()

    nodes = message["estate"]["nodes"]
    assert {i: n["archived"] for i, n in nodes.items()} == {
        "LIVE": False,
        "LIVE-plan": False,
        "LIVE-task": False,
        "OLD": True,
        "OLD-plan": True,
        "OLD-task": True,
    }


def test_hub_moves_a_spec_into_the_archive_when_the_clock_passes_its_boundary(
    hot: Estate,
) -> None:
    hot.spec("SOON", Status.COMPLETED)
    hot.spec("LIVE", Status.READY)
    now = [datetime(2026, 10, 8, 12, 0, tzinfo=UTC)]
    hot.completed("SOON", now[0] - timedelta(days=3) + timedelta(hours=1))
    hub = hot.hub(clock=lambda: now[0])
    socket = FakeSocket()

    async def scenario() -> None:
        await hub.refresh()
        frame = {"type": "subscribe", "id": 1, "reset": True}
        await hub.handle_frame(hub.open_session(socket), json.dumps(frame))
        now[0] += timedelta(minutes=59)
        await hub.refresh()
        now[0] += timedelta(minutes=2)
        await hub.refresh()

    asyncio.run(scenario())

    snapshot, *updates = socket.sent
    assert snapshot["estate"]["nodes"]["SOON"]["archived"] is False
    [update] = updates
    moved = [i["node"] for i in update["items"] if i["op"] == "node"]
    assert {n["id"]: n["archived"] for n in moved} == {
        "SOON": True,
        "SOON-plan": True,
        "SOON-task": True,
    }
    assert update["hash"] == hub.document["meta"]["hash"]


def test_hub_rebuilds_when_only_the_ledger_records_a_completion(hot: Estate) -> None:
    hot.spec("DONE", Status.COMPLETED)
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    hub = hot.hub(clock=lambda: now)

    async def scenario() -> None:
        await hub.refresh()
        hot.completed("DONE", now - timedelta(days=4))
        await hub.refresh()

    asyncio.run(scenario())

    assert hub.document["nodes"]["DONE"]["archived"] is True


def test_static_export_carries_the_archive_flag_and_a_body_for_each_node(
    archived: Estate, tmp_path: Path
) -> None:
    html = export_static_html(archived.root, tmp_path / "out.html").read_text()
    data = json.loads(html.split("window.STATIC_DATA = ", 1)[1].split(";</script>", 1)[0])

    nodes = data["estate"]["nodes"]
    assert {node_id for node_id, node in nodes.items() if node["archived"]} == {
        "OLD",
        "OLD-plan",
        "OLD-task",
    }
    assert {i for i, n in nodes.items() if n["kind"] == "spec" and not n["archived"]} == {"LIVE"}
    assert set(data["bodies"]) == set(nodes)


def test_the_web_archive_reads_the_archive_store(estate: Path) -> None:
    ops = closed_with_test(create_container(estate)).get(Operations)
    spec = ops.add_spec("Finished", slug="S")
    plan = ops.add_plan("p", spec, slug="P", review=False, fix=False)
    task = ops.add_task("t", plan, slug="T")
    ops.add_spec("Current", slug="LIVE")
    tm(estate, "task", "abandon", task, "--note", "dropped")
    tm(estate, "spec", "archive", spec)
    with TestClient(create_app(estate)) as client:
        nodes = client.get("/api/estate").json()["nodes"]
        detail = client.get(f"/api/nodes/{task}").json()

    assert {i for i, n in nodes.items() if n["archived"]} == {spec, plan, task}
    assert nodes[spec]["children"] == [plan]
    assert detail["node"]["id"] == task
    assert detail["sections"][0]["key"] == "abandonment"


def test_a_rebuild_with_no_boundary_passed_and_no_archive_change_skips_the_archive_work(
    hot: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    hot.spec("OLD", Status.COMPLETED)
    hot.spec("LIVE", Status.READY)
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    hot.completed("OLD", now - timedelta(days=4))
    hub = hot.hub(clock=lambda: now)
    calls = {"archive_due": 0, "archive_stores": 0}
    due, stores = live.archive_due, live.archive_stores

    def counting_due(*args: Any) -> list[str]:
        calls["archive_due"] += 1
        return due(*args)

    def counting_stores(*args: Any) -> Any:
        calls["archive_stores"] += 1
        return stores(*args)

    monkeypatch.setattr(live, "archive_due", counting_due)
    monkeypatch.setattr(live, "archive_stores", counting_stores)

    async def scenario() -> None:
        await hub.refresh()
        assert calls == {"archive_due": 1, "archive_stores": 1}
        tm(hot.root, "spec", "add", "Another")
        await hub.refresh()

    asyncio.run(scenario())

    assert calls == {"archive_due": 1, "archive_stores": 1}
    assert hub.document is not None
    assert hub.document["nodes"]["OLD"]["archived"] is True
    assert "S1" in hub.document["nodes"]


def test_a_spec_due_but_not_archived_is_tried_again_once_a_minute_not_on_every_rebuild(
    hot: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    hot.spec("STUCK", Status.COMPLETED)
    clock = {"now": datetime(2026, 10, 8, 12, 0, tzinfo=UTC)}
    hot.completed("STUCK", clock["now"] - timedelta(days=4))
    hub = hot.hub(clock=lambda: clock["now"])
    tries: list[datetime] = []

    def blocked(_root: Path, now: datetime, *_: Any) -> list[str]:
        tries.append(now)
        return []

    monkeypatch.setattr(live, "archive_due", blocked)

    async def scenario() -> None:
        await hub.refresh()
        tm(hot.root, "spec", "add", "Another")
        await hub.refresh()
        assert len(tries) == 1
        assert hub._deadline is not None
        assert hub._deadline <= clock["now"] + live.ARCHIVE_RETRY
        clock["now"] += live.ARCHIVE_RETRY
        await hub.refresh()

    asyncio.run(scenario())

    assert len(tries) == 2
    assert hub.document["nodes"]["STUCK"]["archived"] is False


def test_a_rebuild_reads_the_archive_again_once_it_changes(hot: Estate) -> None:
    hot.spec("LATER", Status.COMPLETED)
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    hot.completed("LATER", now)
    ConfigStore(hot.root).set("archive.automatically_after_hours", "0")
    hub = hot.hub(clock=lambda: now)

    async def scenario() -> None:
        await hub.refresh()
        assert hub.document["nodes"]["LATER"]["archived"] is False
        tm(hot.root, "spec", "archive", "LATER")
        await hub.refresh()

    asyncio.run(scenario())

    assert hub.document["nodes"]["LATER"]["archived"] is True


def test_rows_the_archive_takes_in_never_travel_as_new_events(hot: Estate) -> None:
    hot.spec("SOON", Status.COMPLETED)
    hot.spec("LIVE", Status.READY)
    now = [datetime(2026, 10, 8, 12, 0, tzinfo=UTC)]
    hot.completed("SOON", now[0] - timedelta(days=3) + timedelta(hours=1))
    hub = hot.hub(clock=lambda: now[0])
    socket = FakeSocket()

    async def scenario() -> None:
        await hub.refresh()
        frame = {"type": "subscribe", "id": 1, "reset": True, "windows": {"timeline": {}}}
        await hub.handle_frame(hub.open_session(socket), json.dumps(frame))
        # Written after the hub's last read and archived by the next build: its archive ids
        # pass the hot ids that read saw.
        for _ in range(3):
            hot.ledger.append(
                LedgerEvent(actor_id="tm", command="note", target_id="SOON-task", payload={})
            )
        now[0] += timedelta(hours=2)
        await hub.refresh()
        hot.ledger.append(
            LedgerEvent(actor_id="tm", command="note", target_id="LIVE-task", payload={})
        )
        await hub.refresh()

    asyncio.run(scenario())

    assert hub.document is not None
    assert hub.document["nodes"]["SOON-task"]["archived"] is True
    events = [i["event"] for m in socket.sent[1:] for i in m["items"] if i["op"] == "event"]
    assert [(e["id"][0], e["node"]) for e in events] == [("h", "LIVE-task")]


def test_a_watched_archived_body_keeps_its_steps_across_builds(hot: Estate) -> None:
    hot.spec("OLD", Status.COMPLETED)
    for command, payload in (
        ("task start", {"action": "implement", "agent": "a1", "from": "READY"}),
        ("task complete", {"from": "IMPLEMENTING", "to": "COMPLETED", "event": "complete"}),
    ):
        hot.ledger.append(
            LedgerEvent(actor_id="a1", command=command, target_id="OLD-task", payload=payload)
        )
    tm(hot.root, "spec", "archive", "OLD")
    hot.spec("LIVE", Status.READY)
    hub = hot.hub(clock=lambda: datetime.now(tz=UTC))
    socket = FakeSocket()

    async def scenario() -> None:
        await hub.refresh()
        frame = {"type": "subscribe", "id": 1, "reset": True, "watch": ["OLD-task"]}
        await hub.handle_frame(hub.open_session(socket), json.dumps(frame))
        tm(hot.root, "spec", "add", "Another")
        await hub.refresh()

    asyncio.run(scenario())

    snapshot, update = socket.sent
    assert [s["agent"] for s in snapshot["bodies"]["OLD-task"]["steps"]] == ["a1"]
    assert [i for i in update["items"] if i["op"] in ("body", "section")] == []


def test_an_idle_estate_rebuilds_once_config_yaml_sets_dispatch_slots(hot: Estate) -> None:
    hot.spec("LIVE", Status.READY)
    now = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
    hub = hot.hub(clock=lambda: now)

    async def scenario() -> None:
        await hub.refresh()
        assert hub.document["meta"]["slots"] == 10
        ConfigStore(hot.root).set("dispatch.slots", "12")
        await hub.refresh()

    asyncio.run(scenario())

    assert hub.document["meta"]["slots"] == 12


def test_an_idle_estate_rebuilds_when_a_reservation_lapses(hot: Estate) -> None:
    hot.spec("LIVE", Status.READY)
    clock = {"now": datetime(2026, 10, 8, 12, 0, tzinfo=UTC)}
    hub = hot.hub(clock=lambda: clock["now"])
    RuntimeRepository(hot.db).reserve(
        ["LIVE"], "other", "run-1", clock["now"] + timedelta(minutes=10)
    )
    builds: list[datetime] = []
    real = hub._build

    def counted(watched: set[str]) -> Any:
        builds.append(clock["now"])
        return real(watched)

    hub._build = counted  # type: ignore[method-assign]

    async def scenario() -> None:
        await hub.refresh()
        await hub.refresh()
        assert len(builds) == 1
        clock["now"] += timedelta(minutes=10, seconds=1)
        await hub.refresh()

    asyncio.run(scenario())

    assert len(builds) == 2
