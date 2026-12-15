"""Moving a spec's `land_on` across a dependency edge is refused only while work on that edge
still has to land: an edge whose either end is finished never blocks the move, on any route."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from import_seed import seed_import
from lifecycle_estate import unsynced  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.stepgraph import SnapNode, Snapshot
from taskmanager.engine.validation import _crossings
from taskmanager.web.app import create_app

TARGET = "release/x"

pytestmark = pytest.mark.usefixtures("unsynced")


def tm(root: Path, *args: str, stdin: str | None = None) -> tuple[int, str]:
    result = CliRunner().invoke(app, [*args, "-C", str(root)], input=stdin)
    return result.exit_code, " ".join(result.output.split())


def spec(spec_id: str, tasks: list[dict[str, Any]]) -> str:
    plan = {"id": f"{spec_id}-P", "title": "P", "tasks": tasks}
    return json.dumps({"spec": {"id": spec_id, "title": spec_id}, "plans": [plan]})


def task(task_id: str, status: str, *depends_on: str) -> dict[str, Any]:
    return {"id": task_id, "title": task_id, "status": status, "depends_on": list(depends_on)}


def edge_estate(root: Path, waiter: str, dep: str) -> Path:
    """A and W both land on main, W-P-w waiting on A-P-a, each at the status given."""
    for document in (
        spec("A", [task("A-P-a", dep)]),
        spec("W", [task("W-P-w", waiter, "A-P-a")]),
    ):
        seed_import(root, json.loads(document))
    return root


def by_cli(root: Path) -> tuple[bool, str]:
    code, output = tm(root, "task", "update", "W", "--set", f"land_on={TARGET}")
    return code == 0, output


def by_import(root: Path) -> tuple[bool, str]:
    head = {"id": "W", "title": "W", "frontmatter": {"land_on": TARGET}}
    code, output = tm(root, "import", stdin=json.dumps({"spec": head}))
    return code == 0, output


def by_web(root: Path) -> tuple[bool, str]:
    with TestClient(create_app(root)) as client:
        response = client.patch("/api/nodes/W", json={"land_on": TARGET})
    return response.is_success, response.text


ROUTES: dict[str, Callable[[Path], tuple[bool, str]]] = {
    "cli": by_cli,
    "import": by_import,
    "web": by_web,
}


def land_on(root: Path) -> object:
    with DatabaseManager(root / ".taskmanager") as db:
        node = NodeRepository(db).get_node("W")
    assert node is not None
    return node.frontmatter.get("land_on")


def crossings(waiter: Status, dep: Status) -> list[str]:
    """W (on release/x) under a plan, depending on A (on main), each at the status given."""
    nodes = {
        "A": SnapNode("A", NodeKind.TASK, status=dep, top="main"),
        "W": SnapNode("W", NodeKind.TASK, status=waiter, top=TARGET),
    }
    return [r.message for r in _crossings(Snapshot(nodes, [("W", "A")])).values()]


@pytest.mark.parametrize(
    ("waiter", "dep", "refused"),
    [
        (Status.READY, Status.READY, True),
        (Status.COMPLETED, Status.COMPLETED, False),
        (Status.COMPLETED, Status.READY, False),
        (Status.SUPERSEDED, Status.READY, False),
        (Status.READY, Status.COMPLETED, False),
    ],
)
def test_an_edge_across_two_targets_is_refused_only_while_both_ends_still_land(
    waiter: Status, dep: Status, refused: bool
) -> None:
    found = crossings(waiter, dep)

    assert found == (
        [
            (
                f"W: depends on A, which lands on main, but W lands on {TARGET}; remove the "
                "edge, or land both on one target"
            )
        ]
        if refused
        else []
    )


@pytest.mark.parametrize("route", ROUTES)
def test_moving_land_on_across_an_edge_whose_ends_still_land_is_refused(
    estate: Path, route: str
) -> None:
    root = edge_estate(estate, "READY", "READY")

    accepted, output = ROUTES[route](root)

    assert not accepted
    assert (
        f"W-P-w: depends on A-P-a, which lands on main, but W-P-w lands on {TARGET}; remove "
        "the edge, or land both on one target"
    ) in " ".join(output.split())
    assert land_on(root) is None


@pytest.mark.parametrize("route", ROUTES)
def test_moving_land_on_across_an_edge_with_a_finished_end_is_accepted(
    estate: Path, route: str
) -> None:
    root = edge_estate(estate, "COMPLETED", "READY")

    accepted, output = ROUTES[route](root)

    assert accepted, output
    assert land_on(root) == TARGET
