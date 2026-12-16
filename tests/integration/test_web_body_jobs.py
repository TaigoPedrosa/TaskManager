"""The jobs part of a node's web body sends each job without its result, bar the command a command job runs."""

from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from support.closing import closed_with_test
from support.owned import owned_args
from typer.testing import CliRunner

from integration.flow_estate import copied
from taskmanager.cli.main import app
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.snapshot import SnapshotBuilder
from taskmanager.web.app import create_app
from taskmanager.web.live import LiveHub

runner = CliRunner()
NODE = "S1-P1-a"


def tm(root: Path, *args: str) -> Any:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def build(root: Path) -> None:
    tm(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    assert tm(root, "task", "update", NODE, "--repo", "core").exit_code == 0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("web-body-jobs", build, tmp_path / "estate")


def claim(root: Path) -> dict[str, Any]:
    res = tm(root, "task", "start", NODE, "--agent", "agent-a", "--session", "s")
    assert res.exit_code == 0, res.output
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return step


def test_a_land_job_is_sent_without_its_result_and_a_command_job_with_only_its_command(
    root: Path,
) -> None:
    claim(root)
    assert tm(root, "task", "complete", NODE).exit_code == 0
    assert claim(root)["action"] == "review"
    assert tm(root, "task", "review", NODE, "--approve", "--clean").exit_code == 0
    assert claim(root)["action"] == "merge"
    jobs = JobRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    land = jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id=NODE,
            repo="core",
            target="main",
            result={"own_verify": "FAIL x: boom", "finding": "boom"},
        )
    )
    command = jobs.create(
        Job(
            kind=JobKind.COMMAND,
            node_id=NODE,
            repo="core",
            target="main",
            step="implement",
            result={"command": ["pytest", "-q"], "cwd": ".", "exit_code": 3},
        )
    )

    with TestClient(create_app(root)) as client:
        body = client.get(f"/api/nodes/{NODE}").json()
    sent = {j["id"]: j for j in body["jobs"]}

    assert set(sent[land.id]) == {
        "id",
        "kind",
        "repo",
        "target",
        "state",
        "step",
        "heartbeat",
        "started_at",
        "ended_at",
        "phases",
    }
    assert sent[command.id]["result"] == {"command": ["pytest", "-q"]}


def test_a_live_rebuild_keeps_a_land_job_without_its_result(root: Path) -> None:
    claim(root)
    assert tm(root, "task", "complete", NODE).exit_code == 0
    jobs = JobRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    land = jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id=NODE,
            repo="core",
            target="main",
            result={"own_verify": "FAIL x: boom", "finding": "boom"},
        )
    )
    container = create_container(root)
    try:
        nodes = container.get(NodeRepository)
        hub = LiveHub(
            snapshots=container.get(SnapshotBuilder),
            cache=container.get(CacheRepository),
            node_repo=nodes,
            job_repo=container.get(JobRepository),
            assets_dir=root / ".taskmanager" / "assets",
            condition_ttl=lambda: 300,
            state_db=nodes.db.state_db,
            cache_db=nodes.db.cache_db,
        )
        hub.open()
        try:
            built = hub._build({NODE})
        finally:
            hub.close()
    finally:
        container.close()

    sent = {j["id"]: j for j in built.bodies[NODE]["jobs"]}
    assert "result" not in sent[land.id]
