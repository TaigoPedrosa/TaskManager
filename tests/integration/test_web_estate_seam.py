"""The real CLI writes the `full` seeded estate, and `build_estate` and `GET /api/estate` give it
back field for field."""

import importlib.util
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from dishka import make_container
from fastapi.testclient import TestClient
from support.closing import closed_with_test

from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import TaskManagerProvider
from taskmanager.engine.archive import archive_due
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web import app as web_app
from taskmanager.web.archived import Stores, archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.estate import build_estate

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"
PLAN = "S1-P1"
LATE = f"{PLAN}-late"
ARCHIVED = "ARC-P-t"


def load_seed() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Built:
    def __init__(self, root: Path, now: datetime, estate: dict[str, Any]) -> None:
        self.root = root
        self.now = now
        self.estate = estate

    def run(self, node: str, step: str, round: int = 1) -> dict[str, Any]:
        found = [
            r
            for r in self.estate["runs"]
            if (r["node"], r["step"], r["round"]) == (node, step, round)
        ]
        assert len(found) == 1, (node, step, round, found)
        run: dict[str, Any] = found[0]
        return run

    def waves(self, node: str) -> dict[str, int]:
        return {step: wave for wave, step, _ in self.estate["nodes"][node]["sched"]}

    def events(self, node: str) -> dict[str, Any]:
        db = make_container(TaskManagerProvider(self.root)).get(DatabaseManager)
        return {f"h{e.id}": e for e in LedgerRepository(db).events_of([node])[node]}


def build(root: Path, now: datetime) -> dict[str, Any]:
    container = closed_with_test(make_container(TaskManagerProvider(root)))
    cache = container.get(CacheRepository)
    ttl = ConfigStore(root).project().condition_ttl
    assets = root / ".taskmanager" / "assets"
    view = DisplayView(container.get(SnapshotBuilder), cache, ttl)
    nodes = container.get(NodeRepository)
    hot: Stores = (
        view,
        BodyRepos(nodes, container.get(JobRepository), cache, ttl, assets),
    )
    cold = archive_stores(root, cache, ttl, assets)
    try:
        return build_estate(hot, cold, now)
    finally:
        close_stores(cold)


@pytest.fixture(scope="module")
def identity() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
            patch.setenv(f"GIT_AUTHOR_{key}", value)
            patch.setenv(f"GIT_COMMITTER_{key}", value)
        yield


@pytest.fixture(scope="module")
def built(seeded_copies: Callable[[str], Path], identity: None) -> Built:
    root = seeded_copies("full")
    module = load_seed()
    s = module.Seed(root)
    landed = f"{PLAN}-landed"
    # A dependent implemented after its dependency's merge, with one declared file the target
    # holds and one it does not.
    core = root / "core"
    (core / "existing.txt").write_text("held\n")
    module.git(core, "add", "existing.txt")
    module.git(core, "commit", "-q", "-m", "existing")
    s.add(PLAN, "late", "Implemented after its dependency landed", "--depends-on", landed)
    s.tm("task", "update", LATE, "--set", 'declared_files=["existing.txt","brand-new.txt"]')
    s.implemented(LATE, "agent-l")
    # A step finished in a spec that is then archived, so a run lives in the archive store.
    s.tm("spec", "add", "Archived spec", "--slug", "ARC", "--no-review", "--no-fix")
    s.tm("plan", "add", "Archived plan", "--spec", "ARC", "--slug", "P")
    s.add("ARC-P", "t", "Archived task", "--no-review", "--no-fix")
    s.implemented(ARCHIVED, "agent-arc")
    s.tm("task", "abandon", ARCHIVED, "--note", "Archived with its run.")
    archive_due(root, datetime.now(tz=UTC) + timedelta(days=30))
    s.tm("task", "heartbeat", f"{PLAN}-implementing")
    now = datetime.now(tz=UTC)
    return Built(root, now, build(root, now))


@pytest.mark.parametrize(
    ("node", "step", "outcome", "agent", "model", "route"),
    [
        (f"{PLAN}-landed", "implement", "complete", "agent-a", "sonnet", "standard"),
        (f"{PLAN}-landed", "review", "reject", "reviewer", "sonnet", "standard"),
        (f"{PLAN}-merging", "review", "approve", "reviewer", "sonnet", "standard"),
        (f"{PLAN}-landed", "merge", "merged", "merger", "sonnet", "standard"),
        (f"{PLAN}-failing", "implement", "release", "agent-x", "sonnet", "standard"),
        (f"{PLAN}-held", "implement", "held", "agent-held", "sonnet", "standard"),
        (f"{PLAN}-reviewing", "review", "running", "reviewer", "opus", "strong"),
    ],
)
def test_a_run_the_cli_wrote_comes_back_field_for_field(
    built: Built, node: str, step: str, outcome: str, agent: str, model: str, route: str
) -> None:
    run = built.run(node, step)
    events = built.events(node)

    assert run["id"] == run["start_ev"]
    assert run["id"][0] == "h"
    assert run["round"] == 1
    assert run["node"] == node
    assert run["outcome"] == outcome
    assert (run["agent"], run["model"], run["route"]) == (agent, model, route)
    assert run["tier"] == route
    assert run["harness"] == "claude-code"
    assert run["start"] == events[run["start_ev"]].timestamp.isoformat()
    if outcome in ("running", "held"):
        assert run["end"] is None
        assert run["end_ev"] is None
    else:
        assert run["end_ev"] != run["start_ev"]
        assert run["end"] == events[run["end_ev"]].timestamp.isoformat()
        assert run["end"] >= run["start"]


def test_a_released_step_counts_its_rounds(built: Built) -> None:
    rounds = [built.run(f"{PLAN}-failing", "implement", n) for n in (1, 2, 3)]

    assert [r["outcome"] for r in rounds] == ["release"] * 3
    assert len({r["id"] for r in rounds}) == 3


def test_a_lapsed_lease_holds_its_run_and_a_beating_one_keeps_running(built: Built) -> None:
    assert built.run(f"{PLAN}-held", "implement")["outcome"] == "held"
    assert built.run(f"{PLAN}-implementing", "implement")["outcome"] == "running"


def test_the_runs_come_sorted_by_start_then_id(built: Built) -> None:
    keys = [(r["start"], r["id"][0], int(r["id"][1:])) for r in built.estate["runs"]]

    assert keys == sorted(keys)


def test_a_dependents_past_implement_follows_its_dependencys_merge(built: Built) -> None:
    merge = built.run(f"{PLAN}-landed", "merge")["wave"]
    late = built.run(LATE, "implement")

    assert late["outcome"] == "complete"
    # It also starts after every step the seed ran before it, so it sits past more than the merge.
    assert late["wave"] > merge
    assert built.waves(LATE)["implement"] == late["wave"]


def test_a_step_in_flight_runs_in_the_wave_now(built: Built) -> None:
    now = built.estate["meta"]["wave"]
    # A released run sits in the wave of the retry it waits for, not in the past.
    past = max(
        r["wave"]
        for r in built.estate["runs"]
        if r["outcome"] not in ("running", "held", "release")
    )

    assert now == past + 1
    for node, step in [
        (f"{PLAN}-implementing", "implement"),
        (f"{PLAN}-held", "implement"),
        (f"{PLAN}-reviewing", "review"),
        (f"{PLAN}-fixing", "fix"),
        (f"{PLAN}-merging", "merge"),
    ]:
        assert built.run(node, step)["wave"] == now
        assert built.waves(node)[step] == now


def test_a_ready_task_is_simulated_at_the_wave_now_and_its_merge_at_the_next(
    built: Built,
) -> None:
    now = built.estate["meta"]["wave"]
    ready = built.waves(f"{PLAN}-ready")

    assert ready["implement"] == now
    assert ready["merge"] == now + 1


def test_a_task_held_by_an_open_decision_is_placed_past_the_last_simulated_wave(
    built: Built,
) -> None:
    waiting = built.waves(f"{PLAN}-waiting")
    simulated = [
        w for node in ("blocked", "ready", "queued") for w in built.waves(f"{PLAN}-{node}").values()
    ]
    open_holds = [d["holds"] for d in built.estate["decisions"] if d["id"] == "decision-keep"]

    assert open_holds == [[f"{PLAN}-waiting"]]
    assert waiting["implement"] == max(simulated) + 1
    assert waiting["merge"] == waiting["implement"] + 1


def test_a_container_merges_the_wave_after_its_last_child_merges(built: Built) -> None:
    nodes = built.estate["nodes"]
    plan = nodes[PLAN]
    child_merges = [built.waves(c)["merge"] for c in plan["children"] if "merge" in built.waves(c)]

    assert plan["merge"] == max(child_merges) + 1
    assert nodes["S1"]["merge"] == built.waves(PLAN)["merge"] + 1
    assert nodes["S1"]["merge"] > plan["merge"]
    assert nodes["OLD"]["merge"] is None


def test_the_total_reaches_the_last_scheduled_wave(built: Built) -> None:
    last = max(w for n in built.estate["nodes"].values() for w, _, _ in n["sched"])

    assert built.estate["meta"]["total"] == last


def test_decisions_come_back_open_answered_and_withdrawn(built: Built) -> None:
    by_id = {d["id"]: d for d in built.estate["decisions"]}

    keep, date, rnd = by_id["decision-keep"], by_id["decision-date"], by_id["decision-round"]
    assert keep["state"] == "open"
    assert keep["chosen"] is None
    assert keep["options"] == [
        ["all", "All", "Every source", False],
        ["changed", "Changed", "Only changed sources", True],
    ]
    assert keep["spec"] == "S1"
    assert date["state"] == "answered"
    assert date["chosen"] == "end"
    assert date["rationale"] == "Readers look for the close."
    assert date["at"] is not None
    assert rnd["state"] == "withdrawn"
    assert rnd["withdrawn_reason"] == "Settled by the data format."
    assert rnd["chosen"] is None


def test_a_declared_file_is_new_on_its_target_or_already_there(built: Built) -> None:
    whole = [["", "exclusive"]]
    assert built.estate["nodes"][LATE]["files"] == [
        ["existing.txt", False, whole],
        ["brand-new.txt", True, whole],
        [f"{LATE}.absent", True, whole],
    ]


def test_no_node_the_server_sends_carries_an_archived_flag(
    seeded_copies: Callable[[str], Path],
) -> None:
    estate = build(seeded_copies("full"), datetime.now(tz=UTC))

    assert any(node.startswith("OLD") for node in estate["nodes"])
    assert not any("archived" in node for node in estate["nodes"].values())


def test_an_archived_spec_comes_back_with_its_nodes_and_its_run(built: Built) -> None:
    nodes = built.estate["nodes"]

    assert all(i in nodes for i in ("OLD", "OLD-P", "OLD-P-t", "ARC", "ARC-P", ARCHIVED))
    run = built.run(ARCHIVED, "implement")
    assert run["id"][0] == "a"
    assert run["start_ev"] == run["id"]
    assert run["end_ev"][0] == "a"
    assert run["outcome"] == "complete"
    assert built.estate["meta"]["specs"] == ["S1", "S2", "OLD", "FIN", "ARC"]


def test_the_api_answers_what_build_estate_builds_at_the_same_instant(
    built: Built, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Frozen:
            return built.now  # type: ignore[return-value]

    monkeypatch.setattr(web_app, "datetime", Frozen)
    with TestClient(web_app.create_app(built.root)) as client:
        got = client.get("/api/estate")

    assert got.status_code == 200
    assert got.json() == built.estate
