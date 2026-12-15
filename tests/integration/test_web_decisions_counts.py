"""Integration tests for `/api/decisions`' `counts`."""

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import DecisionStatus
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.web.app import create_app


@pytest.fixture(scope="module")
def client(estate_template: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[TestClient]:
    root = tmp_path_factory.mktemp("counts") / "estate"
    shutil.copytree(estate_template, root, symlinks=True)
    with DatabaseManager(root / ".taskmanager") as manager:
        node_repo = NodeRepository(manager)
        for i in range(2):
            node_repo.save_node(Node(id=f"decision-open-{i}", kind=NodeKind.DECISION, title="Open"))
        node_repo.save_node(
            Node(
                id="decision-answered-1",
                kind=NodeKind.DECISION,
                title="Answered",
                status=DecisionStatus.ANSWERED,
            )
        )
        for i in range(3):
            node_repo.save_node(
                Node(
                    id=f"decision-withdrawn-{i}",
                    kind=NodeKind.DECISION,
                    title="Withdrawn",
                    status=DecisionStatus.WITHDRAWN,
                )
            )
    with TestClient(create_app(root)) as shared:
        yield shared


def test_counts_hold_every_status_with_no_filter(client: TestClient) -> None:
    res = client.get("/api/decisions")
    assert res.status_code == 200
    assert res.json()["counts"] == {"open": 2, "answered": 1, "withdrawn": 3}


def test_counts_hold_every_status_under_a_status_filter(client: TestClient) -> None:
    res = client.get("/api/decisions", params={"status": "withdrawn"})
    assert res.status_code == 200
    body = res.json()
    assert len(body["items"]) == 3
    assert body["counts"] == {"open": 2, "answered": 1, "withdrawn": 3}


def test_counts_hold_every_status_across_a_page_boundary(client: TestClient) -> None:
    res = client.get("/api/decisions", params={"status": "withdrawn", "limit": "1"})
    assert res.status_code == 200
    body = res.json()
    assert len(body["items"]) == 1
    assert body["next"] is not None
    assert body["counts"] == {"open": 2, "answered": 1, "withdrawn": 3}
