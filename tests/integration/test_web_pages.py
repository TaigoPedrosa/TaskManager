"""Non-live HTTP reads: `/api/decisions`, and the page, its item redirect and `/ws` booted the way `tm web` does."""

import shutil
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Node, NodeRelation
from taskmanager.core.status import DecisionStatus, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.web import ui
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub


def _seed(root: Path) -> None:
    with DatabaseManager(root / ".taskmanager") as manager:
        node_repo = NodeRepository(manager)
        _seed_basic(node_repo)
        _seed_decisions(node_repo)


def _seed_basic(node_repo: NodeRepository) -> None:
    node_repo.save_node(Node(id="S1", kind=NodeKind.SPEC, title="Spec One"))
    node_repo.save_node(Node(id="S1-P1", kind=NodeKind.PLAN, title="Plan One"))
    node_repo.add_relation(
        NodeRelation(source_id="S1", target_id="S1-P1", relation_type=RelationType.CONTAINS)
    )
    node_repo.save_node(
        Node(id="S1-P1-T1", kind=NodeKind.TASK, title="Task One", priority=70, status=Status.READY)
    )
    node_repo.add_relation(
        NodeRelation(source_id="S1-P1", target_id="S1-P1-T1", relation_type=RelationType.CONTAINS)
    )
    node_repo.save_node(
        Node(id="S1-P1-T2", kind=NodeKind.TASK, title="Task Two", priority=60, status=Status.READY)
    )
    node_repo.add_relation(
        NodeRelation(source_id="S1-P1", target_id="S1-P1-T2", relation_type=RelationType.CONTAINS)
    )


def _seed_decisions(node_repo: NodeRepository) -> None:
    for suffix, day in (("a", 1), ("b", 2), ("c", 3)):
        node_repo.save_node(
            Node(
                id=f"decision-{suffix}",
                kind=NodeKind.DECISION,
                title=f"Decision {suffix.upper()}?",
                status=DecisionStatus.OPEN,
                created_at=datetime(2024, 1, day, tzinfo=UTC),
            )
        )


@pytest.fixture(scope="module")
def seeded(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("pages") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    _seed(root)
    return root


@pytest.fixture(scope="module")
def client(seeded: Path) -> Iterator[TestClient]:
    with TestClient(create_app(seeded)) as shared:
        yield shared


# -- /api/decisions: newest first, paginated, today's item shape kept ----------------------------


def test_decisions_page_newest_first_and_page_through_with_a_stable_cursor(
    client: TestClient,
) -> None:
    page1 = client.get("/api/decisions", params={"limit": "2"}).json()
    assert [d["id"] for d in page1["items"]] == ["decision-c", "decision-b"]
    assert page1["next"] is not None
    assert set(page1["items"][0]) == {
        "id",
        "title",
        "status",
        "priority",
        "created_at",
        "decision",
        "attachments",
    }

    page2 = client.get("/api/decisions", params={"limit": "2", "cursor": page1["next"]}).json()
    assert [d["id"] for d in page2["items"]] == ["decision-a"]
    assert page2["next"] is None


def test_decisions_status_filter_keeps_only_that_tab(estate: Path) -> None:
    _seed(estate)
    with TestClient(create_app(estate)) as client:
        client.post("/api/decisions/decision-b/answer", json={"text": "because"})

        open_page = client.get("/api/decisions", params={"status": "open"}).json()
        assert [d["id"] for d in open_page["items"]] == ["decision-c", "decision-a"]

        answered_page = client.get("/api/decisions", params={"status": "answered"}).json()
        assert [d["id"] for d in answered_page["items"]] == ["decision-b"]


def test_decisions_cursor_from_a_different_status_filter_is_400(client: TestClient) -> None:
    page = client.get("/api/decisions", params={"status": "open", "limit": "1"}).json()
    cursor = page["next"]
    assert cursor is not None

    res = client.get("/api/decisions", params={"cursor": cursor})
    assert res.status_code == 400


# -- the page: every view, the item redirect and /ws ---------------------------------------------

VIEWS = ("/", "/now", "/decisions", "/specs", "/map", "/stats", "/timeline")


def test_the_lifespan_builds_the_estate_before_any_request(
    seeded: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refresh = LiveHub.refresh
    built: list[bool] = []

    async def recording(self: LiveHub) -> None:
        await refresh(self)
        built.append(self.document is not None)

    monkeypatch.setattr(LiveHub, "refresh", recording)
    with TestClient(create_app(seeded)):
        # The lifespan awaits its refresh before it creates the loop's task, so the first call is its own.
        assert built
        assert built[0] is True


def test_every_view_answers_one_document_with_every_client_file_inlined(
    client: TestClient,
) -> None:
    static = Path(ui.__file__).with_name("static")
    pages = {path: client.get(path) for path in VIEWS}

    assert {path: res.status_code for path, res in pages.items()} == dict.fromkeys(VIEWS, 200)
    for res in pages.values():
        assert "<!--slot:" not in res.text
        assert res.text == pages["/"].text
        for name in ui._JS_FILES:
            assert (static / "js" / name).read_text().strip() in res.text


def test_an_item_path_redirects_to_its_view_with_the_item_query(client: TestClient) -> None:
    for view in ("now", "decisions", "specs", "map", "stats", "timeline"):
        res = client.get(f"/{view}/S1-P1-T1", follow_redirects=False)
        assert res.status_code == 307
        assert res.headers["location"] == f"/{view}?item=S1-P1-T1"


def test_ws_answers_a_v2_subscribe_with_a_snapshot_holding_the_estate(client: TestClient) -> None:
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "subscribe", "id": 7, "reset": True, "watch": [], "windows": {}})
        frame = ws.receive_json()

    assert frame["type"] == "snapshot"
    assert frame["re"] == 7
    assert {"S1", "S1-P1", "S1-P1-T1", "S1-P1-T2"} <= set(frame["estate"]["nodes"])
    assert frame["estate"]["meta"]["hash"] == frame["hash"]
