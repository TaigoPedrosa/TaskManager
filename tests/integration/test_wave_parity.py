"""The estate document's current wave and `tm wave discover` read the same graph rules, so their
`chosen` must agree exactly -- including under a live condition and a container's repository order."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import planned_now
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import ConditionStage, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import Operations

runner = CliRunner()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    DatabaseManager(tmp_path / ".taskmanager").init_all()
    return tmp_path


def _set_status(root: Path, node_id: str, status: Status) -> None:
    node_repo = NodeRepository(DatabaseManager(root / ".taskmanager"))
    node = node_repo.get_node(node_id)
    assert node is not None
    node.status = status
    node_repo.save_node(node)


def test_wave_one_matches_discover_under_a_claim_condition_and_a_repo_order(root: Path) -> None:
    ops = create_container(root).get(Operations)
    for repo in ("api", "alpha", "zeta"):
        subprocess.run(["git", "init", "-q", str(root / repo)], check=True)
        ConfigStore(root).set(f"repos.{repo}.gates.main.command", "true")

    held_spec = ops.add_spec("Held", slug="H")
    held_plan = ops.add_plan("Held", held_spec, slug="P", review=False, fix=False)
    held_task = ops.add_task("Held", held_plan, slug="T")
    ops.update_node(held_task, repo="api")
    ops.add_condition(held_task, "flag", f"test -f {root / 'never-written'}", ConditionStage.CLAIM)

    merge_spec = ops.add_spec("Merge", slug="M")
    container = ops.add_plan("Merge", merge_spec, slug="Q", review=False, fix=False)
    child_alpha = ops.add_task("Alpha", container, slug="A")
    ops.update_node(child_alpha, repo="alpha")
    child_zeta = ops.add_task("Zeta", container, slug="Z")
    ops.update_node(child_zeta, repo="zeta")
    _set_status(root, child_alpha, Status.COMPLETED)
    _set_status(root, child_zeta, Status.COMPLETED)
    _set_status(root, container, Status.IMPLEMENTED)

    ConfigStore(root).set("repo_order", "[zeta, alpha]")

    res = runner.invoke(
        cli_app,
        [
            "wave",
            "discover",
            "--session",
            "sess",
            "--slots",
            "5",
            "--max-strong",
            "5",
            "--path",
            str(root),
        ],
    )
    assert res.exit_code == 0, res.stdout
    chosen = json.loads(res.stdout.splitlines()[0])["chosen"]

    assert [c["id"] for c in chosen] == [container]
    assert [c["repos"] for c in chosen] == [["zeta", "alpha"]]
    assert planned_now(root) == sorted((c["id"], c["action"]) for c in chosen)


def _discover(root: Path, session: str, *args: str) -> list[str]:
    res = runner.invoke(
        cli_app,
        ["wave", "discover", "--session", session, "--max-strong", "5", "--path", str(root), *args],
    )
    assert res.exit_code == 0, res.stdout
    return [c["id"] for c in json.loads(res.stdout.splitlines()[0])["chosen"]]


def test_wave_one_leaves_out_a_node_another_runs_discovery_reserved(root: Path) -> None:
    ops = create_container(root).get(Operations)
    subprocess.run(["git", "init", "-q", str(root / "api")], check=True)
    ConfigStore(root).set("repos.api.gates.main.command", "true")
    spec = ops.add_spec("Spec", slug="S")
    plan = ops.add_plan("Plan", spec, slug="P", review=False, fix=False)
    first = ops.add_task("First", plan, slug="A", priority=90)
    second = ops.add_task("Second", plan, slug="B", priority=80)
    for task in (first, second):
        ops.update_node(task, repo="api")

    assert _discover(root, "other", "--slots", "1", "--reserve", "r1") == [first]
    chosen = _discover(root, "sess", "--slots", "5")

    assert chosen == [second]
    assert [node for node, _ in planned_now(root)] == chosen
