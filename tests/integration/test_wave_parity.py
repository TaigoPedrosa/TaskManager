"""The estate document's current wave and `tm wave discover` read the same graph rules, so their
`chosen` must agree exactly -- including under a live condition and a container's repository order."""

import json
import subprocess
import sys
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from dishka import make_container

from integration.flow_estate import copied, quick_tm  # noqa: F401

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import planned_now
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.status import ConditionStage, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.di.container import TaskManagerProvider, create_container
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import Operations
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.archived import Stores, archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.estate import build_estate

runner = CliRunner()


def _set_status(root: Path, node_id: str, status: Status) -> None:
    with DatabaseManager(root / ".taskmanager") as db:
        node_repo = NodeRepository(db)
        node = node_repo.get_node(node_id)
        assert node is not None
        node.status = status
        node_repo.save_node(node)


def build_conditioned(root: Path) -> None:
    with closing(create_container(root)) as container:
        _build_conditioned(root, container.get(Operations))


def _build_conditioned(root: Path, ops: Operations) -> None:
    for repo in ("api", "alpha", "zeta"):
        subprocess.run(["git", "init", "-q", str(root / repo)], check=True)
        ConfigStore(root).set(f"repos.{repo}.gates.main.command", "true")
        ConfigStore(root).set(f"repos.{repo}.gates.main.failing_pattern", r"^(FAIL \S+)$")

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


def test_wave_one_matches_discover_under_a_claim_condition_and_a_repo_order(
    conditioned: Path,
) -> None:
    root = conditioned
    res = runner.invoke(cli_app, ["wave", "discover", "--session", "sess", "--path", str(root)])
    assert res.exit_code == 0, res.stdout
    chosen = json.loads(res.stdout.splitlines()[0])["chosen"]

    assert [c["id"] for c in chosen] == ["M-Q"]
    assert [c["repos"] for c in chosen] == [["zeta", "alpha"]]
    assert planned_now(root) == sorted((c["id"], c["action"]) for c in chosen)


def _discover(root: Path, session: str, *args: str) -> list[str]:
    res = runner.invoke(
        cli_app,
        ["wave", "discover", "--session", session, "--path", str(root), *args],
    )
    assert res.exit_code == 0, res.stdout
    return [c["id"] for c in json.loads(res.stdout.splitlines()[0])["chosen"]]


def tm(root: Path, *args: str) -> None:
    res = runner.invoke(cli_app, [*args, "-C", str(root)])
    assert res.exit_code == 0, (args, res.output)


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def claimable(root: Path, plan: str, names: dict[str, bool]) -> list[str]:
    """A spec `plan` with one claimable task in the repository `core` per name, in priority order,
    each declaring a file of its own; a name mapped to True routes to the strong tier."""
    tm(root, "spec", "add", plan, "--slug", plan, "--no-review", "--no-fix")
    tm(root, "plan", "add", plan, "--spec", plan, "--slug", "P")
    tasks = []
    for n, (name, strong) in enumerate(names.items()):
        task = f"{plan}-P-{name}"
        tm(root, "task", "add", name, "--plan", f"{plan}-P", "--slug", name, "--repo", "core")
        tm(root, "task", "update", task, "--priority", str(90 - n))
        tm(root, "task", "update", task, "--set", f'declared_files=["{name}.py"]')
        if strong:
            tm(root, "task", "update", task, "--models", "strong")
        tasks.append(task)
    return tasks


def build(root: Path, now: datetime) -> dict[str, Any]:
    """The estate document as the web builds it, at the clock `now`."""
    with closing(make_container(TaskManagerProvider(root))) as container:
        cache = container.get(CacheRepository)
        ttl = ConfigStore(root).project().condition_ttl
        assets = root / ".taskmanager" / "assets"
        view = DisplayView(container.get(SnapshotBuilder), cache, ttl)
        hot: Stores = (
            view,
            BodyRepos(
                container.get(NodeRepository), container.get(JobRepository), cache, ttl, assets
            ),
        )
        cold = archive_stores(root, cache, ttl, assets)
        try:
            return build_estate(hot, cold, now)
        finally:
            close_stores(cold)


def wave_one(doc: dict[str, Any]) -> list[str]:
    """The nodes the estate document plans a new step for in its current wave."""
    wave = doc["meta"]["wave"]
    return sorted(
        node_id
        for node_id, node in doc["nodes"].items()
        for at, _, state in node["sched"]
        if state == "planned" and at == wave
    )


def _fixture(name: str, build: Callable[[Path], None]) -> Any:
    @pytest.fixture(name=name.split("-")[-1])
    def estate_of(tmp_path: Path) -> Path:
        return copied(name, lambda root: (build(root), planned_now(root)), tmp_path / "estate")

    return estate_of


def build_four(root: Path) -> None:
    claimable(root, "S", {name: False for name in ("a", "b", "c", "d")})
    tm(root, "config", "set", "dispatch.wave_size", "1")
    tm(root, "config", "set", "dispatch.slots", "3")


def build_strong(root: Path) -> None:
    claimable(root, "S", {"a": True, "b": True, "c": True, "d": False})
    tm(root, "config", "set", "dispatch.max_strong", "1")


def build_reserved(root: Path) -> None:
    claimable(root, "O", {"first": False})
    claimable(root, "S", {"second": False, "third": False})
    tm(root, "config", "set", "dispatch.wave_size", "1")
    tm(root, "config", "set", "dispatch.slots", "2")


def build_three(root: Path) -> None:
    claimable(root, "S", {name: False for name in ("a", "b", "c")})
    tm(root, "config", "set", "dispatch.wave_size", "1")
    tm(root, "config", "set", "dispatch.slots", "2")


def test_wave_one_matches_discover_with_a_step_another_session_runs(four: Path) -> None:
    root = four
    tasks = [f"S-P-{name}" for name in ("a", "b", "c", "d")]
    tm(root, "task", "start", tasks[0], "--agent", "a0", "--session", "other")

    chosen = _discover(root, "sess")

    assert len(chosen) == 2
    assert tasks[0] not in chosen
    assert [node for node, _ in planned_now(root)] == sorted(chosen)


def test_wave_one_matches_discover_with_a_strong_step_running(strong: Path) -> None:
    root = strong
    tasks = [f"S-P-{name}" for name in ("a", "b", "c", "d")]
    tm(root, "task", "start", tasks[0], "--agent", "a0", "--session", "other")

    chosen = _discover(root, "sess")

    assert chosen == [tasks[3]]
    assert [node for node, _ in planned_now(root)] == chosen


def test_wave_one_leaves_out_a_node_another_runs_discovery_reserved(reserved: Path) -> None:
    root = reserved
    assert _discover(root, "other", "--spec", "O", "--reserve", "r1") == ["O-P-first"]

    chosen = _discover(root, "sess")

    # The reservation fills one of the two slots, so the third task waits for the next wave.
    assert chosen == ["S-P-second"]
    assert [node for node, _ in planned_now(root)] == chosen


def test_a_lapsed_lease_nobody_swept_fills_no_slot_of_wave_one(three: Path) -> None:
    root = three
    tasks = [f"S-P-{name}" for name in ("a", "b", "c")]
    tm(root, "task", "start", tasks[0], "--agent", "a0", "--session", "other")
    with DatabaseManager(root / ".taskmanager") as db:
        (lease,) = RuntimeRepository(db).list_leases()
    assert lease.ttl_seconds is not None
    lapsed = lease.last_heartbeat + timedelta(seconds=lease.ttl_seconds + 1)

    assert wave_one(build(root, lapsed - timedelta(seconds=2))) == [tasks[1]]
    assert wave_one(build(root, lapsed)) == [tasks[1], tasks[2]]


conditioned = _fixture("wave-parity-conditioned", build_conditioned)
four = _fixture("wave-parity-four", build_four)
strong = _fixture("wave-parity-strong", build_strong)
reserved = _fixture("wave-parity-reserved", build_reserved)
three = _fixture("wave-parity-three", build_three)
