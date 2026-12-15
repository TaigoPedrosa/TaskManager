"""`LiveHub` and the `/ws` v2 protocol: one detect-build-broadcast cycle per `refresh()`, each
session diffed against the estate document it was last sent."""

import asyncio
import functools
import json
import logging
import shutil
import socket
import sqlite3
import sys
import threading
from collections.abc import Awaitable, Callable, Generator
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pytest
import uvicorn
from fastapi.testclient import TestClient
from support.schemas import from_a_newer_tm
from websockets.client import ClientProtocol
from websockets.extensions.permessage_deflate import (
    ClientPerMessageDeflateFactory,
    PerMessageDeflate,
)
from websockets.uri import parse_uri

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lockscope import lock_domain
from taskmanager.core.models import (
    FileLock,
    Lease,
    LedgerEvent,
    Node,
    NodeRelation,
    NodeSection,
)
from taskmanager.core.status import Action, DecisionStatus, Merge, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import archive_path, archived_repo
from taskmanager.engine.config import LEASE_TTL_DEFAULTS
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web import live
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub, Session
from taskmanager.web.ui import bundle_hash

# tests/perf/estate.py has no __init__.py alongside it, so it is only importable once its own
# directory is on sys.path -- true already when a full run collects it first, not when this
# file's own suite runs alone.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "perf"))
from estate import LARGE, SCALE, SMALL
from estate import seed as seed_nodes
from support.clock import START
from support.leases import take_lease


def run_async[**P](fn: Callable[P, Awaitable[None]]) -> Callable[P, None]:
    """Runs an `async def test_...` on its own event loop: no test in this project uses
    pytest-asyncio, and one function's worth of `asyncio.run` beats adding it."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(fn(*args, **kwargs))

    return wrapper


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, message: dict[str, Any]) -> None:
        self.sent.append(message)


class Estate:
    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.node_repo = NodeRepository(db)
        self.runtime_repo = RuntimeRepository(db)
        self.job_repo = JobRepository(db)
        self.cache = CacheRepository(db)
        self.ledger = LedgerRepository(db)
        self.builder = SnapshotBuilder(self.node_repo, self.runtime_repo, self.job_repo)
        self.assets_dir = db.taskmanager_dir / "assets"
        self.hubs: list[LiveHub] = []

    def close(self) -> None:
        for hub in self.hubs:
            hub.close()
        self.db.close()

    @property
    def root(self) -> Path:
        return self.db.taskmanager_dir.parent

    def add(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        parent: str | None = None,
        **fields: object,
    ) -> None:
        self.node_repo.save_node(
            Node.model_validate({"id": node_id, "kind": kind, "title": node_id, **fields})
        )
        if parent is not None:
            self.node_repo.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )

    def update(self, node_id: str, **fields: object) -> None:
        node = self.node_repo.get_node(node_id)
        assert node is not None
        self.node_repo.save_node(node.model_copy(update=fields))

    def depend(self, dependent: str, dependency: str) -> None:
        self.node_repo.add_relation(
            NodeRelation(
                source_id=dependent, target_id=dependency, relation_type=RelationType.DEPENDS_ON
            )
        )

    def log(self, node_id: str, command: str, payload: dict[str, Any]) -> str:
        event = LedgerEvent(actor_id="t", command=command, target_id=node_id, payload=payload)
        self.ledger._insert(event)
        return f"h{event.id}"

    def start(self, node_id: str, action: str = "implement") -> str:
        return self.log(node_id, "task start", {"action": action, "agent": "a1", "from": "READY"})

    def lease(
        self, node_id: str, ttl_seconds: int | None = 300, last_heartbeat: datetime | None = None
    ) -> None:
        snapshot = SnapshotBuilder(
            self.node_repo, self.runtime_repo, JobRepository(self.db)
        ).build()
        domain = lock_domain(snapshot, node_id, Action.IMPLEMENT)
        assert not take_lease(
            self.runtime_repo,
            Lease(
                task_id=node_id,
                agent_id="agent-1",
                session_id="s1",
                branch_name=f"tm/{node_id}",
                action=Action.IMPLEMENT,
                ttl_seconds=ttl_seconds,
                last_heartbeat=last_heartbeat or START,
            ),
            [FileLock(domain=domain, file_path=f"src/{node_id}.py", task_id=node_id)],
        )

    def hub(self, clock: Any = None, stop: Callable[[], None] | None = None) -> LiveHub:
        kwargs: dict[str, Any] = {} if clock is None else {"clock": clock}
        if stop is not None:
            kwargs["stop"] = stop
        hub = LiveHub(
            snapshots=self.builder,
            cache=self.cache,
            node_repo=self.node_repo,
            job_repo=self.job_repo,
            assets_dir=self.assets_dir,
            condition_ttl=lambda: 300,
            state_db=self.db.state_db,
            cache_db=self.db.cache_db,
            **kwargs,
        )
        hub.open()
        self.hubs.append(hub)
        return hub


@pytest.fixture(scope="module")
def archive_template(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """An empty `archive.db`, which the first read of an archive builds and syncs to disk."""
    root = tmp_path_factory.mktemp("archive") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    archived_repo(root).db.close()
    return archive_path(root)


@pytest.fixture
def estate(estate: Path, archive_template: Path) -> Generator[Estate]:
    """The template estate with the ledger `tm init` and `tm config set` wrote emptied, so a
    test's first event is its own."""
    shutil.copy(archive_template, archive_path(estate))
    db = DatabaseManager(estate / ".taskmanager")
    with closing(sqlite3.connect(db.ledger_db)) as conn, conn:
        conn.execute("DELETE FROM ledger_events")
    built = Estate(db)
    yield built
    built.close()


def _socket(session: Session) -> FakeSocket:
    assert isinstance(session.websocket, FakeSocket)
    return session.websocket


LIVE: dict[str, Any] = {"from": None, "to": None}


async def subscribe(
    hub: LiveHub,
    session: Session,
    req_id: int,
    *,
    watch: list[str] | None = None,
    windows: dict[str, dict[str, Any]] | None = None,
    reset: bool = False,
) -> dict[str, Any]:
    frame = {
        "type": "subscribe",
        "id": req_id,
        "watch": watch or [],
        "windows": windows or {},
        "reset": reset,
    }
    await hub.handle_frame(session, json.dumps(frame))
    return _socket(session).sent[-1]


async def started(estate: Estate, **kwargs: Any) -> tuple[LiveHub, Session]:
    """A hub built once, and one session holding its snapshot."""
    hub = estate.hub()
    await hub.refresh()
    session = hub.open_session(FakeSocket())
    await subscribe(hub, session, 1, reset=True, **kwargs)
    return hub, session


def ops(message: dict[str, Any], op: str) -> list[dict[str, Any]]:
    return [item for item in message["items"] if item["op"] == op]


# -- snapshot and update ----------------------------------------------------------------------


@run_async
async def test_a_reset_subscribe_answers_the_document_its_windows_and_bodies(
    estate: Estate,
) -> None:
    estate.add("S1", NodeKind.SPEC)
    estate.add("T1", NodeKind.TASK, parent="S1")
    estate.start("T1")
    hub = estate.hub()
    await hub.refresh()
    session = hub.open_session(FakeSocket())

    message = await subscribe(hub, session, 1, reset=True, watch=["T1"], windows={"item": LIVE})

    assert message["type"] == "snapshot"
    assert message["re"] == 1
    assert message["estate"] == hub.document
    assert set(message["estate"]["nodes"]) == {"S1", "T1"}
    assert message["hash"] == message["estate"]["meta"]["hash"]
    assert [e["cmd"] for e in message["windows"]["item"]["events"]] == ["task start"]
    assert message["windows"]["item"]["total"] == 1
    assert message["bodies"].keys() == {"T1"}
    assert set(message) == {"type", "re", "hash", "bundle", "estate", "windows", "bodies"}


@run_async
async def test_a_subscribe_without_reset_answers_the_ops_since_what_the_session_was_sent(
    estate: Estate,
) -> None:
    estate.add("S1", NodeKind.SPEC)
    estate.add("D1", NodeKind.DECISION, status=DecisionStatus.OPEN)
    run = estate.start("S1")
    hub = estate.hub()
    await hub.refresh()

    fresh = hub.open_session(FakeSocket())
    everything = await subscribe(hub, fresh, 1)
    held = await subscribe(hub, fresh, 2)

    assert everything["type"] == "update"
    assert everything["re"] == 1
    assert everything["hash"] == hub.document["meta"]["hash"]
    assert [i["node"]["id"] for i in ops(everything, "node")] == ["S1"]
    assert [i["run"]["id"] for i in ops(everything, "run")] == [run]
    assert [i["decision"]["id"] for i in ops(everything, "decision")] == ["D1"]
    assert [i["meta"] for i in ops(everything, "meta")] == [hub.document["meta"]]
    assert held["items"] == []


# -- entity ops -------------------------------------------------------------------------------


@run_async
async def test_a_changed_node_travels_as_its_own_node_op(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.READY)
    estate.add("T2", NodeKind.TASK, status=Status.READY)
    hub, session = await started(estate)
    unsubscribed = hub.open_session(FakeSocket())

    estate.update("T1", title="renamed")
    await hub.refresh()

    assert _socket(unsubscribed).sent == []
    message = _socket(session).sent[-1]
    assert (message["type"], message["re"]) == ("update", None)
    assert message["items"] == [{"op": "node", "node": hub.document["nodes"]["T1"]}]
    assert message["items"][0]["node"]["title"] == "renamed"
    assert message["hash"] == hub.document["meta"]["hash"]
    assert message["bundle"] == bundle_hash()


@run_async
async def test_a_new_run_travels_as_a_run_op(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.READY)
    hub, session = await started(estate)

    run = estate.start("T1")
    await hub.refresh()

    [item] = ops(_socket(session).sent[-1], "run")
    assert (item["run"]["id"], item["run"]["node"], item["run"]["outcome"]) == (
        run,
        "T1",
        "running",
    )


@run_async
async def test_a_changed_decision_travels_as_a_decision_op(estate: Estate) -> None:
    estate.add("D1", NodeKind.DECISION, status=DecisionStatus.OPEN)
    hub, session = await started(estate)

    estate.update("D1", status=DecisionStatus.WITHDRAWN)
    await hub.refresh()

    [item] = ops(_socket(session).sent[-1], "decision")
    assert (item["decision"]["id"], item["decision"]["state"]) == ("D1", "withdrawn")


@run_async
async def test_a_new_spec_changes_meta_and_travels_as_a_meta_op(estate: Estate) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub, session = await started(estate)

    estate.add("S2", NodeKind.SPEC)
    await hub.refresh()

    message = _socket(session).sent[-1]
    [item] = ops(message, "meta")
    assert item["meta"] == hub.document["meta"]
    assert item["meta"]["specs"] == ["S1", "S2"]
    assert [i["node"]["id"] for i in ops(message, "node")] == ["S2"]


@run_async
async def test_what_leaves_the_document_travels_as_a_drop_with_its_kind(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.READY)
    estate.add("D1", NodeKind.DECISION, status=DecisionStatus.OPEN)
    run = estate.start("T1")
    hub, session = await started(estate)

    estate.log("T1", "task start undone", {"from": "IMPLEMENTING"})
    with closing(sqlite3.connect(estate.db.state_db)) as conn, conn:
        conn.execute("DELETE FROM nodes WHERE id = 'D1'")
    await hub.refresh()

    drops = ops(_socket(session).sent[-1], "drop")
    assert drops == [
        {"op": "drop", "kind": "run", "id": run},
        {"op": "drop", "kind": "decision", "id": "D1"},
    ]


@run_async
async def test_a_tick_with_no_change_sends_nothing_to_any_session(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.IMPLEMENTING, claimed_from=Status.READY)
    estate.lease("T1")
    estate.start("T1")
    hub, idle = await started(estate, windows={"timeline": LIVE})
    watching = hub.open_session(FakeSocket())
    await subscribe(hub, watching, 1, reset=True, watch=["T1"], windows={"timeline": LIVE})

    await hub.refresh()
    assert len(_socket(watching).sent) == 1
    # A heartbeat rebuilds the document and moves only the lease, which no document entity holds.
    estate.runtime_repo.heartbeat("T1")
    await hub.refresh()

    assert len(_socket(idle).sent) == 1


@run_async
async def test_a_lease_going_stale_with_no_write_sends_its_run_as_held(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.IMPLEMENTING, claimed_from=Status.READY)
    ttl = LEASE_TTL_DEFAULTS[Action.IMPLEMENT]
    beat = START
    estate.lease("T1", ttl_seconds=ttl, last_heartbeat=beat)
    estate.start("T1")
    clock = {"now": beat}
    hub = estate.hub(clock=lambda: clock["now"])
    await hub.refresh()
    session = hub.open_session(FakeSocket())
    snapshot = await subscribe(hub, session, 1, reset=True)
    assert [r["outcome"] for r in snapshot["estate"]["runs"]] == ["running"]

    clock["now"] = beat + timedelta(seconds=ttl + 1)
    await hub.refresh()

    [item] = ops(_socket(session).sent[-1], "run")
    assert item["run"]["outcome"] == "held"


@run_async
async def test_an_expired_condition_result_does_not_keep_the_hub_rebuilding(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("T1", NodeKind.TASK)
    estate.cache.put_condition("T1", 0, "true", 0)
    with estate.db.get_cache_connection() as conn:
        conn.execute("UPDATE condition_results SET checked_at = '2000-01-01 00:00:00'")
        conn.commit()
    hub = estate.hub()
    builds: list[None] = []
    original = hub._build
    monkeypatch.setattr(hub, "_build", lambda w: (builds.append(None), original(w))[1])

    await hub.refresh()
    await hub.refresh()
    await hub.refresh()

    assert len(builds) == 1


@run_async
async def test_a_stale_lease_does_not_keep_the_hub_rebuilding(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("T1", NodeKind.TASK, status=Status.IMPLEMENTING, claimed_from=Status.READY)
    estate.lease("T1", ttl_seconds=1, last_heartbeat=START - timedelta(hours=1))
    hub = estate.hub(clock=lambda: START)
    builds: list[None] = []
    original = hub._build
    monkeypatch.setattr(hub, "_build", lambda w: (builds.append(None), original(w))[1])

    await hub.refresh()
    await hub.refresh()

    assert len(builds) == 1


# -- windows and events -----------------------------------------------------------------------


@run_async
async def test_a_subscribe_that_changes_a_window_answers_a_window_op_for_it_alone(
    estate: Estate,
) -> None:
    estate.add("T1", NodeKind.TASK)
    estate.add("T2", NodeKind.TASK)
    estate.start("T1")
    estate.start("T2")
    hub, session = await started(estate, windows={"timeline": LIVE, "item": LIVE})

    message = await subscribe(
        hub, session, 2, windows={"timeline": LIVE, "item": {**LIVE, "node": "T2"}}
    )

    [item] = ops(message, "window")
    assert item["name"] == "item"
    assert [e["node"] for e in item["events"]] == ["T2"]
    assert item["total"] == 1


@run_async
async def test_a_window_holds_only_the_newest_events_and_counts_them_all(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("taskmanager.web.events.MAX_EVENTS", 2)
    estate.add("T1", NodeKind.TASK)
    events = [estate.log("T1", "note", {}) for _ in range(3)]
    hub = estate.hub()
    await hub.refresh()
    session = hub.open_session(FakeSocket())

    snapshot = await subscribe(hub, session, 1, reset=True, windows={"item": LIVE})

    window = snapshot["windows"]["item"]
    assert [e["id"] for e in window["events"]] == events[:0:-1]
    assert window["total"] == 3


@run_async
async def test_a_new_ledger_row_reaches_each_live_window_it_matches_in_one_event_op(
    estate: Estate,
) -> None:
    estate.add("T1", NodeKind.TASK)
    estate.add("T2", NodeKind.TASK)
    # Set, but still ahead: the row falls inside it, and only the null `to` makes a window live.
    bounded = {"from": None, "to": (START + timedelta(days=1)).isoformat()}
    hub, session = await started(estate, windows={"timeline": LIVE, "item": {**LIVE, "node": "T1"}})
    elsewhere = hub.open_session(FakeSocket())
    await subscribe(
        hub, elsewhere, 1, reset=True, windows={"timeline": bounded, "item": {**LIVE, "node": "T2"}}
    )

    first = estate.start("T1")
    await hub.refresh()
    second = estate.log("T1", "task update", {"title": "x"})
    await hub.refresh()

    [one], [two] = (ops(m, "event") for m in _socket(session).sent[1:])
    assert one["names"] == two["names"] == ["timeline", "item"]
    assert (one["event"]["id"], one["event"]["node"]) == (first, "T1")
    assert two["event"]["id"] == second
    assert [i for m in _socket(elsewhere).sent[1:] for i in ops(m, "event")] == []


WINDOWS = {
    "node": ({"node": "T1"}, {"T1"}),
    "subtree": ({"node": "S1", "subtree": True}, {"S1", "T1"}),
    "types": ({"types": ["steps"]}, {"T1"}),
    "specs": ({"specs": ["S2"]}, {"S2"}),
    "from": ({"from": "2999-01-01T00:00:00+00:00"}, set()),
    "to": ({"to": "2000-01-01T00:00:00+00:00"}, set()),
}


@pytest.mark.parametrize(("window", "nodes"), WINDOWS.values(), ids=WINDOWS.keys())
@run_async
async def test_a_window_holds_the_events_its_bounds_select(
    estate: Estate, window: dict[str, Any], nodes: set[str]
) -> None:
    estate.add("S1", NodeKind.SPEC)
    estate.add("T1", NodeKind.TASK, parent="S1")
    estate.add("S2", NodeKind.SPEC)
    estate.log("S1", "task update", {"title": "x"})
    estate.start("T1")
    estate.log("S2", "task update", {"title": "x"})
    hub = estate.hub()
    await hub.refresh()

    snapshot = await subscribe(
        hub, hub.open_session(FakeSocket()), 1, reset=True, windows={"item": window}
    )

    assert {e["node"] for e in snapshot["windows"]["item"]["events"]} == nodes


@run_async
async def test_a_row_a_window_read_already_holds_is_not_appended_again(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate)
    estate.start("T1")

    window = await subscribe(hub, session, 2, windows={"timeline": LIVE})
    again = await subscribe(hub, session, 3, windows={"timeline": LIVE})
    await hub.refresh()

    assert [e["cmd"] for e in ops(window, "window")[0]["events"]] == ["task start"]
    assert again["items"] == []
    assert ops(_socket(session).sent[-1], "event") == []


@run_async
async def test_a_reset_subscribe_carries_every_window_it_names_even_one_already_held(
    estate: Estate,
) -> None:
    estate.add("T1", NodeKind.TASK)
    estate.start("T1")
    hub, session = await started(estate, windows={"timeline": LIVE})

    snapshot = await subscribe(hub, session, 2, reset=True, windows={"timeline": LIVE})

    assert [e["cmd"] for e in snapshot["windows"]["timeline"]["events"]] == ["task start"]


@run_async
async def test_a_subscribe_that_changes_nothing_reads_no_body_and_no_ledger(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["T1"], windows={"timeline": LIVE})
    reads: list[str] = []
    bodies, events = live.bodies_with_archive, live.read_events
    monkeypatch.setattr(
        live, "bodies_with_archive", lambda *a: (reads.append("bodies"), bodies(*a))[1]
    )
    monkeypatch.setattr(live, "read_events", lambda *a: (reads.append("events"), events(*a))[1])

    await subscribe(hub, session, 2, watch=["T1"], windows={"timeline": LIVE})

    assert reads == []


# -- watched bodies ---------------------------------------------------------------------------


@run_async
async def test_a_reset_subscribe_sends_a_newly_watched_body_with_no_write_at_all(
    estate: Estate,
) -> None:
    estate.add("T1", NodeKind.TASK)
    _, session = await started(estate, watch=["T1"])

    assert _socket(session).sent[-1]["bodies"]["T1"]["node"]["id"] == "T1"


@run_async
async def test_watching_a_body_without_reset_sends_it_as_body_ops(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate)

    message = await subscribe(hub, session, 2, watch=["T1"])

    assert "node" in {item["part"] for item in ops(message, "body")}


@run_async
async def test_a_watched_nodes_rev_change_sends_its_section(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["T1"])

    estate.node_repo.save_section(
        NodeSection(node_id="T1", section_key="body", ordinal=0, header="## Body", content="x")
    )
    await hub.refresh()

    assert ops(_socket(session).sent[-1], "section") == [
        {
            "op": "section",
            "id": "T1",
            "key": "body",
            "section": {"header": "## Body", "content": "x", "ordinal": 0},
        }
    ]


@run_async
async def test_a_section_write_on_an_unwatched_node_sends_no_body_op(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate)

    estate.node_repo.save_section(
        NodeSection(node_id="T1", section_key="body", ordinal=0, header="## Body", content="x")
    )
    await hub.refresh()

    message = _socket(session).sent[-1]
    assert {item["op"] for item in message["items"]} == {"node"}


@run_async
async def test_a_watched_nodes_new_run_sends_its_steps(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["T1"])

    # The ledger writes after the state commit, so this row moves no rev of its own.
    estate.start("T1", "review")
    await hub.refresh()

    [item] = ops(_socket(session).sent[-1], "body")
    assert (item["part"], [s["action"] for s in item["value"]]) == ("steps", ["review"])


@run_async
async def test_a_watched_nodes_event_inside_its_step_sends_its_steps(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    estate.start("T1")
    hub, session = await started(estate, watch=["T1"])

    estate.log("T1", "condition met", {"idx": 0, "needs": "ci green"})
    await hub.refresh()

    message = _socket(session).sent[-1]
    assert ops(message, "run") == []
    [item] = ops(message, "body")
    assert item["part"] == "steps"
    assert item["value"][0]["items"] == [{"idx": 0, "needs": "ci green", "kind": "condition met"}]


@run_async
async def test_a_watched_decision_answered_sends_its_body(estate: Estate) -> None:
    estate.add("D1", NodeKind.DECISION, status=DecisionStatus.OPEN)
    estate.add("T1", NodeKind.TASK, status=Status.READY)
    estate.depend("T1", "D1")
    hub, session = await started(estate, watch=["D1", "T1"])

    estate.update("D1", status=DecisionStatus.ANSWERED, title="Which one, then?")
    await hub.refresh()

    items = ops(_socket(session).sent[-1], "body")
    decision = next(i for i in items if i["id"] == "D1" and i["part"] == "node")
    holder = next(i for i in items if i["id"] == "T1" and i["part"] == "dependency_details")
    assert (decision["value"]["status"], decision["value"]["title"]) == (
        "ANSWERED",
        "Which one, then?",
    )
    assert holder["value"][0]["finished"] is True


@run_async
async def test_an_id_the_estate_does_not_hold_is_watched_without_a_body(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["nope"])

    update = await subscribe(hub, session, 2, watch=["nope"])
    estate.update("T1", title="renamed")
    await hub.refresh()

    assert _socket(session).sent[0]["bodies"] == {}
    assert update["items"] == []
    assert ops(_socket(session).sent[-1], "body") == []


@run_async
async def test_a_body_is_sent_once_its_watched_id_appears(estate: Estate) -> None:
    hub, session = await started(estate, watch=["T9"])

    estate.add("T9", NodeKind.TASK)
    await hub.refresh()

    assert ops(_socket(session).sent[-1], "body")[0]["value"]["id"] == "T9"


@run_async
async def test_an_unwatched_ids_body_is_dropped(estate: Estate) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["T1"])

    await subscribe(hub, session, 2, watch=[])
    estate.node_repo.save_section(
        NodeSection(node_id="T1", section_key="body", ordinal=0, header="## Body", content="x")
    )
    await hub.refresh()

    assert session.sent_bodies == {}
    assert hub._bodies == {}
    assert ops(_socket(session).sent[-1], "section") == []


@run_async
async def test_a_landed_dependency_refreshes_a_watched_dependents_body(estate: Estate) -> None:
    # B's own entry never moves when A lands: its relations are refreshed off the same build's
    # view instead.
    estate.add("A", NodeKind.TASK, status=Status.READY)
    estate.add("B", NodeKind.TASK, status=Status.READY)
    estate.depend("B", "A")
    hub, session = await started(estate, watch=["B"])
    assert _socket(session).sent[-1]["bodies"]["B"]["dependency_details"][0]["status"] == "READY"

    estate.update("A", status=Status.COMPLETED)
    await hub.refresh()

    dep_item = next(
        i for i in ops(_socket(session).sent[-1], "body") if i["part"] == "dependency_details"
    )
    assert dep_item["value"][0]["status"] == "COMPLETED"
    assert dep_item["value"][0]["finished"] is True


@run_async
async def test_an_ancestors_merge_change_refreshes_a_watched_nodes_chains(estate: Estate) -> None:
    estate.add("S", NodeKind.SPEC)
    estate.add("P", NodeKind.PLAN, parent="S", merge=Merge.SPEC)
    estate.add("T", NodeKind.TASK, parent="P", merge=Merge.PARENT)
    hub, session = await started(estate, watch=["T"])
    assert _socket(session).sent[-1]["bodies"]["T"]["node"]["base_chain"] == ["P", "main"]

    estate.update("P", merge=Merge.PARENT)
    await hub.refresh()

    node_item = next(
        i for i in ops(_socket(session).sent[-1], "body") if i["id"] == "T" and i["part"] == "node"
    )
    assert node_item["value"]["base_chain"] == ["P", "S", "main"]
    assert node_item["value"]["landing_chain"] == ["T", "P", "S"]


# -- refused frames ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        json.dumps({"type": "ping", "id": 2}),
        json.dumps({"type": "subscribe", "id": 2, "watch": [f"n{i}" for i in range(201)]}),
        json.dumps({"type": "subscribe", "id": 2, "windows": {"other": LIVE}}),
        json.dumps(
            {
                "type": "subscribe",
                "id": 2,
                "windows": dict.fromkeys(("timeline", "item", "fifth"), LIVE),
            }
        ),
        json.dumps({"type": "subscribe", "id": 2, "windows": {"item": {"types": ["nope"]}}}),
        json.dumps({"type": "subscribe", "id": 2, "windows": {"item": {"from": "2026-01-01"}}}),
    ],
    ids=[
        "invalid-json",
        "unknown-type",
        "201-watch-ids",
        "unknown-window",
        "5-windows",
        "event-type",
        "time-without-zone",
    ],
)
@run_async
async def test_a_refused_frame_answers_error_and_changes_nothing(estate: Estate, text: str) -> None:
    estate.add("T1", NodeKind.TASK)
    hub, session = await started(estate, watch=["T1"], windows={"item": LIVE})
    before = (session.sent, set(session.watch), dict(session.windows), dict(session.sent_bodies))

    await hub.handle_frame(session, text)

    assert _socket(session).sent[-1]["type"] == "error"
    assert (session.sent, session.watch, session.windows, session.sent_bodies) == before


@run_async
async def test_a_subscribe_before_any_document_is_built_answers_error(estate: Estate) -> None:
    hub = estate.hub()
    session = hub.open_session(FakeSocket())

    message = await subscribe(hub, session, 1, reset=True)

    assert (message["type"], message["re"]) == ("error", 1)
    assert session.sent is None


# -- the build runs off the session lock -------------------------------------------------------


@run_async
async def test_a_subscribe_is_answered_while_a_build_is_held_open(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub, _ = await started(estate)
    entered, release = threading.Event(), threading.Event()
    build = live.build_estate

    def held(*args: Any) -> dict[str, Any]:
        entered.set()
        assert release.wait(timeout=10)
        return build(*args)

    monkeypatch.setattr(live, "build_estate", held)
    estate.add("S2", NodeKind.SPEC)
    refresh = asyncio.create_task(hub.refresh())
    assert await asyncio.to_thread(entered.wait, 10)

    other = hub.open_session(FakeSocket())
    answer = await subscribe(hub, other, 1, reset=True, watch=["S1"])
    release.set()
    await refresh

    assert set(answer["estate"]["nodes"]) == {"S1"}
    assert answer["bodies"].keys() == {"S1"}
    assert set(hub.document["nodes"]) == {"S1", "S2"}
    assert [i["node"]["id"] for i in ops(_socket(other).sent[-1], "node")] == ["S2"]
    # The build began before the subscribe watched S1, and keeps the body the subscribe built.
    assert hub._bodies.keys() == {"S1"}


@run_async
async def test_a_build_reads_the_body_of_a_watched_id_no_subscribe_has_stored_yet(
    estate: Estate,
) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub, _ = await started(estate)

    built = hub._build({"S1"})

    assert built.bodies.keys() == {"S1"}


@run_async
async def test_a_build_that_raises_is_logged_with_its_traceback_and_retried_after_the_backoff(
    estate: Estate, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    estate.add("S1", NodeKind.SPEC)
    clock = {"now": START}
    hub = estate.hub(clock=lambda: clock["now"])
    await hub.refresh()
    session = hub.open_session(FakeSocket())
    await subscribe(hub, session, 1, reset=True)
    build = live.build_estate
    attempts: list[int] = []

    def flaky(*args: Any) -> dict[str, Any]:
        attempts.append(1)
        if len(attempts) < 3:
            raise sqlite3.OperationalError("database is locked")
        return build(*args)

    monkeypatch.setattr(live, "build_estate", flaky)
    estate.add("S2", NodeKind.SPEC)
    with caplog.at_level(logging.WARNING, logger="taskmanager.web.live"):
        await hub.refresh()
        await hub.refresh()

    assert len(attempts) == 1
    [record] = [r for r in caplog.records if r.name == "taskmanager.web.live"]
    assert "database is locked" in record.getMessage()
    assert record.exc_info is not None
    other = hub.open_session(FakeSocket())
    served = await subscribe(hub, other, 1, reset=True)
    assert set(served["estate"]["nodes"]) == {"S1"}
    assert len(_socket(session).sent) == 1

    clock["now"] += live.BUILD_RETRY
    await hub.refresh()
    assert len(attempts) == 2
    await hub.refresh()
    assert len(attempts) == 2

    clock["now"] += live.BUILD_RETRY
    await hub.refresh()

    assert len(attempts) == 3
    assert [i["node"]["id"] for i in ops(_socket(session).sent[-1], "node")] == ["S2"]


class ClosedSocket(FakeSocket):
    async def send_json(self, message: dict[str, Any]) -> None:
        raise RuntimeError("websocket is closed")


@run_async
async def test_a_socket_that_closed_mid_broadcast_leaves_the_others_their_update(
    estate: Estate,
) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub = estate.hub()
    await hub.refresh()
    closed, open_ = hub.open_session(ClosedSocket()), hub.open_session(FakeSocket())
    for session in (closed, open_):
        await hub.handle_frame(session, json.dumps({"type": "subscribe", "id": 1, "reset": True}))

    estate.add("S2", NodeKind.SPEC)
    await hub.refresh()

    assert [m["type"] for m in _socket(open_).sent] == ["snapshot", "update"]


class GatedSocket(FakeSocket):
    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def send_json(self, message: dict[str, Any]) -> None:
        self.entered.set()
        await self.release.wait()
        await super().send_json(message)


class WatchedLock(asyncio.Lock):
    def __init__(self) -> None:
        super().__init__()
        self.contended = asyncio.Event()

    async def acquire(self) -> Literal[True]:
        if self.locked():
            self.contended.set()
        return await super().acquire()


@run_async
async def test_a_subscribe_during_a_broadcast_is_answered_after_the_broadcast(
    estate: Estate,
) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub = estate.hub()
    lock = WatchedLock()
    hub._lock = lock
    await hub.refresh()
    first = hub.open_session(FakeSocket())
    gated = GatedSocket()
    gated.release.set()
    slow = hub.open_session(gated)
    second = hub.open_session(FakeSocket())
    for session in (first, slow, second):
        await subscribe(hub, session, 1, reset=True)
    gated.release.clear()
    gated.entered.clear()
    _socket(second).sent.clear()

    estate.add("S2", NodeKind.SPEC)
    broadcast = asyncio.create_task(hub.refresh())
    await gated.entered.wait()
    reply = asyncio.create_task(subscribe(hub, second, 2, reset=True))
    contended = asyncio.create_task(lock.contended.wait())
    # Returns when the subscribe is either answered or queued on the lock the broadcast holds;
    # no time decides which.
    await asyncio.wait({reply, contended}, return_when=asyncio.FIRST_COMPLETED)
    assert not reply.done()
    assert lock.locked()
    assert _socket(second).sent == []
    gated.release.set()
    await asyncio.gather(broadcast, reply)

    assert [m["type"] for m in _socket(second).sent] == ["update", "snapshot"]


# -- the app ----------------------------------------------------------------------------------


def test_ledger_watcher_last_event_id_and_connection_manager_are_gone_from_app_py() -> None:
    import taskmanager.web.app as app_module

    source = Path(app_module.__file__).read_text()
    for gone in ("ledger_watcher", "last_event_id", "ConnectionManager"):
        assert gone not in source


@run_async
async def test_a_subscribe_whose_answer_raises_gets_an_error_frame_and_keeps_the_socket(
    estate: Estate, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    estate.add("S1", NodeKind.SPEC)
    hub, session = await started(estate)

    def broken(*args: Any) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hub, "_ensure_bodies", broken)
    with caplog.at_level(logging.ERROR, logger="taskmanager.web.live"):
        answer = await subscribe(hub, session, 7, watch=["S1"])

    assert answer["type"] == "error"
    assert answer["re"] == 7
    assert any(r.exc_info for r in caplog.records)


def _move_schema_past(estate: Estate) -> None:
    with closing(sqlite3.connect(estate.db.state_db)) as conn, conn:
        from_a_newer_tm(conn)


@run_async
async def test_a_refresh_that_meets_a_schema_that_moved_logs_it_and_stops_the_server(
    estate: Estate, caplog: pytest.LogCaptureFixture
) -> None:
    estate.add("S1", NodeKind.SPEC)
    stopped: list[int] = []
    hub = estate.hub(stop=lambda: stopped.append(1))
    await hub.refresh()
    _move_schema_past(estate)

    with caplog.at_level(logging.ERROR, logger="taskmanager.web.live"):
        await hub.refresh()

    assert stopped == [1]
    assert any(
        r.levelno == logging.ERROR
        and "took the state steps 9999_from_a_newer_tm" in r.getMessage()
        and "restart it with the installed tm" in r.getMessage()
        for r in caplog.records
    )


@run_async
async def test_a_refresh_that_raises_anything_else_keeps_the_document_and_never_stops(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    estate.add("S1", NodeKind.SPEC)
    stopped: list[int] = []
    hub = estate.hub(stop=lambda: stopped.append(1))
    await hub.refresh()
    kept = hub.document

    def broken(watched: set[str]) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(hub, "_build", broken)
    estate.add("S2", NodeKind.SPEC)
    await hub.refresh()

    assert stopped == []
    assert hub.document is kept


def test_the_live_loop_survives_a_refresh_that_raises(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []
    recovered = threading.Event()

    async def flaky_refresh(self: LiveHub) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("database is locked")
        if len(calls) >= 3:
            recovered.set()

    monkeypatch.setattr(LiveHub, "refresh", flaky_refresh)

    with TestClient(create_app(estate.root)):
        assert recovered.wait(timeout=10)


def test_the_real_app_answers_ws_with_the_protocol(estate: Estate) -> None:
    estate.add("S1", NodeKind.SPEC)

    # `with` runs the app's lifespan (uvicorn always does; a client built without it never
    # sends the ASGI startup message, so the hub would never have built at all).
    with TestClient(create_app(estate.root)) as client, client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 1, "watch": [], "windows": {}, "reset": True})
        message = ws.receive_json()

    assert message["type"] == "snapshot"
    assert list(message["estate"]["nodes"]) == ["S1"]


# -- budgets by estate size ------------------------------------------------


def _seed_runs(db: DatabaseManager, runs: int) -> None:
    """`runs` claims, each released, spread round robin over the estate's tasks."""
    with closing(sqlite3.connect(db.state_db)) as conn, conn:
        tasks = [r[0] for r in conn.execute("SELECT id FROM nodes WHERE kind = 'task'")]
    rows = []
    for i in range(runs):
        for offset, command, payload in (
            (0, "task start", {"action": "implement", "agent": "a1", "from": "READY"}),
            (1, "task release", {"from": "IMPLEMENTING", "to": "READY", "event": "release"}),
        ):
            at = START + timedelta(seconds=2 * i + offset)
            rows.append(
                (
                    at.strftime("%Y-%m-%d %H:%M:%S.%f"),
                    "a1",
                    command,
                    tasks[i % len(tasks)],
                    json.dumps(payload),
                    "{}",
                )
            )
    with closing(sqlite3.connect(db.ledger_db)) as conn, conn:
        conn.executemany(
            "INSERT INTO ledger_events "
            "(timestamp, actor_id, command, target_id, payload_json, diff_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )


def _wire_snapshot(app: Any) -> tuple[dict[str, Any], int, list[Any]]:
    """The reset snapshot as `tm web`'s uvicorn sends it to a client that negotiates
    permessage-deflate, with the bytes that carried it on the wire and the extensions in force."""
    # The listener is already accepting, so the connect below queues until the server starts.
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    # uvloop leaves libuv's process-wide signal pipe open for the life of the process, so a test
    # that picks it leaks two descriptors the loop never gives back; the bytes on the wire do not
    # depend on the loop.
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", loop="asyncio"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
    thread.start()
    try:
        client = ClientProtocol(
            parse_uri(f"ws://127.0.0.1:{port}/ws"),
            extensions=[ClientPerMessageDeflateFactory()],
            max_size=None,
        )
        with socket.create_connection(("127.0.0.1", port), timeout=60) as conn:
            client.send_request(client.connect())
            conn.sendall(b"".join(client.data_to_send()))
            while not client.events_received():
                data = conn.recv(65536)
                assert data, "the server closed before the handshake"
                client.receive_data(data)

            client.send_text(
                json.dumps(
                    {"type": "subscribe", "id": 1, "watch": [], "windows": {}, "reset": True}
                ).encode()
            )
            conn.sendall(b"".join(client.data_to_send()))
            wire = 0
            frames: list[Any] = []
            while not frames:
                data = conn.recv(65536)
                assert data
                wire += len(data)
                client.receive_data(data)
                frames = client.events_received()
        [frame] = frames
        return json.loads(frame.data), wire, client.extensions
    finally:
        server.should_exit = True
        thread.join(timeout=10)


WIRE_BYTES_PER_ITEM = 100


@pytest.fixture
def sized(
    estate_template: Path, tmp_path_factory: pytest.TempPathFactory
) -> Generator[Callable[[dict[str, int], int], Estate]]:
    """`sized(size, runs)`: a new estate of that many nodes and released claims."""
    made: list[Estate] = []

    def make(size: dict[str, int], runs: int) -> Estate:
        root = tmp_path_factory.mktemp("sized") / "estate"
        shutil.copytree(estate_template, root, symlinks=True)
        estate = Estate(seed_nodes(root, **size).db)
        made.append(estate)
        _seed_runs(estate.db, runs)
        return estate

    yield make
    for estate in made:
        estate.close()


def _wire_bytes_and_ops(estate: Estate) -> tuple[int, int]:
    """The wire bytes of the reset snapshot and the item count it carries; the same estate's
    idle refresh sends nothing and one write sends one node op."""
    snapshot, wire, extensions = _wire_snapshot(create_app(estate.root))
    assert [type(e) for e in extensions] == [PerMessageDeflate]
    assert snapshot["type"] == "snapshot"
    assert snapshot["windows"] == {}

    async def run() -> tuple[FakeSocket, list[dict[str, Any]]]:
        hub = estate.hub()
        await hub.refresh()
        session = hub.open_session(FakeSocket())
        await subscribe(hub, session, 1, reset=True)

        await hub.refresh()
        idle = list(_socket(session).sent[1:])

        estate.update("P0-T0", title="renamed")
        await hub.refresh()
        return _socket(session), idle

    fake, idle = asyncio.run(run())

    assert idle == []
    [write] = fake.sent[1:]
    assert [(i["op"], i["node"]["id"]) for i in write["items"]] == [("node", "P0-T0")]
    return wire, len(snapshot["estate"]["nodes"]) + len(snapshot["estate"]["runs"])


def _assert_wire_grows_within_budget(
    sized: Callable[[dict[str, int], int], Estate],
    small: tuple[dict[str, int], int],
    large: tuple[dict[str, int], int],
) -> None:
    (small_wire, small_items), (large_wire, large_items) = (
        _wire_bytes_and_ops(sized(*case)) for case in (small, large)
    )
    assert large_items > small_items
    assert large_wire - small_wire <= WIRE_BYTES_PER_ITEM * (large_items - small_items)


def test_the_snapshot_wire_grows_within_its_per_item_budget_from_a_small_to_a_larger_estate(
    sized: Callable[[dict[str, int], int], Estate],
) -> None:
    _assert_wire_grows_within_budget(sized, (SMALL, 10), (LARGE, 100))


@pytest.mark.scale
def test_the_snapshot_wire_grows_within_its_per_item_budget_to_1000_nodes_and_5000_runs(
    sized: Callable[[dict[str, int], int], Estate],
) -> None:
    _assert_wire_grows_within_budget(sized, (LARGE, 100), (SCALE, 5000))
