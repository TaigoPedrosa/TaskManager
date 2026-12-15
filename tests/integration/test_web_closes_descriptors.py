"""A web app entered and left, a static export, a hub and the archive stores each leave no
connection open under the estate; the cyclic collector is off so a connection nothing closed
stays open."""

import asyncio
import gc
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dishka import Container
from fastapi.testclient import TestClient
from support.owned import owned_args
from typer.testing import CliRunner

from integration.flow_estate import copied
from integration.test_cli_closes_descriptors import held, leaving_nothing_open
from taskmanager.cli.commands.web import _checked_web_root
from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import LedgerEvent, Node, NodeRelation
from taskmanager.core.status import Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.claims import Claims
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web import app as app_module
from taskmanager.web import live as live_module
from taskmanager.web.app import create_app
from taskmanager.web.archived import ColdStores, Stores, archive_stores
from taskmanager.web.live import LiveHub
from taskmanager.web.static_export import export_static_html

runner = CliRunner()
OLD = "OLD"


def build(root: Path) -> None:
    with DatabaseManager(root / ".taskmanager") as db:
        nodes = NodeRepository(db)
        parent: str | None = None
        for node_id, kind in (
            (OLD, NodeKind.SPEC),
            (f"{OLD}-plan", NodeKind.PLAN),
            (f"{OLD}-task", NodeKind.TASK),
        ):
            nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=Status.COMPLETED))
            if parent is not None:
                nodes.add_relation(
                    NodeRelation(
                        source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                    )
                )
            parent = node_id
        LedgerRepository(db).append(
            LedgerEvent(
                timestamp=datetime.now(tz=UTC) - timedelta(days=4),
                actor_id="tm",
                command="rollup",
                target_id=OLD,
                payload={"from": "READY", "to": "COMPLETED"},
            )
        )
    args = owned_args(root, ("spec", "archive", OLD))
    res = runner.invoke(cli_app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("web-closes-descriptors", build, tmp_path / "estate")


def test_a_web_app_entered_and_left_leaves_no_connection_open(root: Path) -> None:
    with leaving_nothing_open(root), TestClient(create_app(root)) as client:
        assert client.get("/api/estate").status_code == 200
        assert client.get("/api/nodes/OLD-task").status_code == 200
        assert client.get("/api/events").status_code == 200


def test_an_archived_view_request_closes_the_archive_stores_it_opened(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Stores] = []

    def recording(*args: Any) -> Stores:
        stores = archive_stores(*args)
        opened.append(stores)
        return stores

    monkeypatch.setattr(app_module, "archive_stores", recording)
    with TestClient(create_app(root)) as client:
        assert client.get("/api/estate").status_code == 200
        assert client.get("/api/nodes/OLD-task").status_code == 200
        assert len(opened) == 2
        # SQLite keeps a closed connection's descriptor while another connection to the file is
        # open, so what a request closed is read from the manager, not from /proc.
        assert [stores[1].node_repo.db._all_conns for stores in opened] == [[], []]


def test_a_static_export_leaves_no_connection_open(root: Path, tmp_path: Path) -> None:
    with leaving_nothing_open(root):
        export_static_html(root, tmp_path / "out" / "page.html")
    assert (tmp_path / "out" / "page.html").exists()


def hub_over(root: Path, container: Container) -> LiveHub:
    nodes = container.get(NodeRepository)
    return LiveHub(
        snapshots=container.get(SnapshotBuilder),
        cache=container.get(CacheRepository),
        node_repo=nodes,
        job_repo=container.get(JobRepository),
        assets_dir=root / ".taskmanager" / "assets",
        condition_ttl=lambda: 300,
        state_db=nodes.db.state_db,
        cache_db=nodes.db.cache_db,
    )


def test_a_hub_never_opened_holds_no_descriptor(root: Path) -> None:
    container = create_container(root)
    try:
        before = held(root)
        hub_over(root, container)
        assert held(root) == before
    finally:
        container.close()


def test_a_hub_closes_what_it_opened_and_every_cold_store_it_replaced(root: Path) -> None:
    container = create_container(root)
    try:
        hub = hub_over(root, container)
        before = held(root)
        gc.collect()
        gc.disable()
        try:
            hub.open()
            asyncio.run(hub.refresh())
            first = hub._cold()
            runner.invoke(cli_app, [*owned_args(root, ("spec", "unarchive", OLD)), "-C", str(root)])
            assert hub._cold() is not first
            hub.close()
            left = {
                fd: t
                for fd, t in held(root).items()
                if before.get(fd) != t and t.endswith("archive.db")
            }
            assert not left, sorted(left.values())
        finally:
            gc.enable()
    finally:
        container.close()


def test_the_web_export_command_leaves_no_connection_open(root: Path, tmp_path: Path) -> None:
    out = tmp_path / "out.html"
    with leaving_nothing_open(root):
        res = runner.invoke(
            cli_app, [*owned_args(root, ("web", "export", "-o", str(out))), "-C", str(root)]
        )
    assert res.exit_code == 0, res.output
    assert out.exists()


def test_the_web_root_check_leaves_no_connection_open(root: Path) -> None:
    with leaving_nothing_open(root):
        assert _checked_web_root("127.0.0.1", root, expose=False) == root.resolve()


def test_leaving_the_app_closes_the_claims_it_opened(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[Claims] = []
    close = Claims.close

    def recording(self: Claims) -> None:
        closed.append(self)
        close(self)

    monkeypatch.setattr(Claims, "close", recording)
    with TestClient(create_app(root)):
        assert closed == []
    assert len(closed) == 1


def test_cold_stores_open_once_and_close_only_what_they_opened(root: Path) -> None:
    container = create_container(root)
    try:
        cache = container.get(CacheRepository)
        opened: list[Stores] = []

        def open_stores() -> Stores:
            opened.append(archive_stores(root, cache, 300, root))
            return opened[-1]

        cold = ColdStores(open_stores)
        cold.close()
        assert opened == []
        assert cold() is cold()
        assert len(opened) == 1
        cold.close()
        assert opened[0][1].node_repo.db._all_conns == []
        cold.close()
    finally:
        container.close()


def test_a_cold_store_replaced_while_a_reader_holds_it_stays_readable(root: Path) -> None:
    container = create_container(root)
    try:
        hub = hub_over(root, container)
        hub.open()
        try:
            held_view, held_repos = hub._cold()
            runner.invoke(cli_app, [*owned_args(root, ("spec", "unarchive", OLD)), "-C", str(root)])
            assert hub._cold()[0] is not held_view
            with held_repos.node_repo.db.get_state_connection() as conn:
                conn.execute("SELECT 1 FROM nodes").fetchall()
        finally:
            hub.close()
    finally:
        container.close()


def test_a_cold_store_replaced_twice_closes_the_first_one_only(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[Stores] = []
    real = live_module.close_stores

    def recording(stores: Stores) -> None:
        closed.append(stores)
        real(stores)

    monkeypatch.setattr(live_module, "close_stores", recording)
    container = create_container(root)
    try:
        hub = hub_over(root, container)
        hub.open()
        first = hub._cold()
        runner.invoke(cli_app, [*owned_args(root, ("spec", "unarchive", OLD)), "-C", str(root)])
        second = hub._cold()
        assert closed == []
        runner.invoke(cli_app, [*owned_args(root, ("spec", "archive", OLD)), "-C", str(root)])
        assert hub._cold() is not second
        assert closed == [first]
        hub.close()
    finally:
        container.close()
