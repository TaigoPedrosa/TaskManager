"""`build_estate` over a throwaway estate: its nodes, runs and decisions read from the hot and
archive stores and the repository's git, and every step placed on one wave numbering."""

import gc
import logging
import shutil
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient
from lifecycle_estate import commit, gated, git, make_repo, push_main
from support.closing import closed_with_test
from support.durations import shared
from support.proofs import checked
from support.repos import template
from support.seeds import checkpoint
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.models import (
    Condition,
    Finding,
    Job,
    Lease,
    LedgerEvent,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
)
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import (
    IN_STEP,
    Action,
    DecisionStatus,
    FindingState,
    JobKind,
    JobState,
    Merge,
    Outcome,
    Severity,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import _ensure_archive, archive_spec, copy_to_archive
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import (
    DispatchConfig,
    Gate,
    ModelsConfig,
    ProjectConfig,
    RepoConfig,
    project_name,
)
from taskmanager.engine.decisions import DecisionAnswer, DecisionData, DecisionOption
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web import estate
from taskmanager.web.app import create_app
from taskmanager.web.archived import archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.estate import EstateError, build_estate


@contextmanager
def unsynced() -> Generator[None]:
    """Every sqlite commit and git write inside returns without waiting for the disk: a test
    reads its own writes, and a machine running many suites at once spends its time in fsync."""
    real = sqlite3.connect

    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real(*args, **kwargs)
        conn.execute("PRAGMA synchronous = OFF")
        return conn

    patch = pytest.MonkeyPatch()
    patch.setattr(sqlite3, "connect", connect)
    patch.setenv("GIT_CONFIG_COUNT", "2")
    patch.setenv("GIT_CONFIG_KEY_1", "core.fsync")
    patch.setenv("GIT_CONFIG_VALUE_1", "none")
    try:
        yield
    finally:
        patch.undo()


_BUILT: dict[str, Path] = {}


def stores(factory: pytest.TempPathFactory | None = None) -> Path:
    """The databases `init_all` writes and the archive's, built once per process under the run's
    base temp directory; the first call hands the factory."""
    if "stores" not in _BUILT:
        assert factory is not None, "fast_templates builds the stores first"
        _BUILT["stores"] = _build_stores(factory)
    return _BUILT["stores"]


def _build_stores(factory: pytest.TempPathFactory) -> Path:
    with shared():
        root = factory.mktemp("stores")
        tm_dir = root / ".taskmanager"
        tm_dir.mkdir()
        with DatabaseManager(tm_dir) as manager:
            manager.init_all()
        _ensure_archive(root)
        # A connection left open would checkpoint into the template when it is collected.
        gc.collect()
        checkpoint(root)
        for log in root.rglob("*.db-*"):
            log.unlink()
        return tm_dir


def copy_stores(tm_dir: Path, *, archive: bool = False) -> None:
    ignore = None if archive else shutil.ignore_patterns("archive.db")
    shutil.copytree(stores(), tm_dir, symlinks=True, dirs_exist_ok=True, ignore=ignore)


@pytest.fixture(autouse=True, scope="module")
def fast_templates(tmp_path_factory: pytest.TempPathFactory) -> Generator[None]:
    """Builds the estate and repository templates under the module's own cost, not the first
    test's, and runs the module without waiting on the disk."""
    with unsynced():
        stores(tmp_path_factory)
        template()
        yield


def make_estate(
    tmp_path: Path,
    repos: tuple[str, ...] = ("api",),
    config: ProjectConfig | None = None,
    *,
    archive: bool = False,
) -> Claims:
    root = tmp_path / "estate"
    root.mkdir()
    for name in repos:
        make_repo(root, name)
    cfg = config or gated(*repos)
    copy_stores(root / ".taskmanager", archive=archive)
    (root / ".taskmanager" / "config.yaml").write_text(
        yaml.safe_dump(cfg.model_dump(mode="json", exclude_defaults=True))
    )
    return closed_with_test(Claims.open(root, cfg))


T0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
NOW = T0 + timedelta(days=30)

NODE_FIELDS = {
    "id", "kind", "title", "status", "state", "blocked_by", "rev", "created", "archived", "parent", "children", "deps",
    "dependents", "review", "fix", "investigations", "resume_at", "repo", "target", "branch", "land", "sched", "files",
    "findings_open", "verify_failing",
}  # fmt: skip
RUN_FIELDS = {
    "id", "node", "step", "round", "start", "end", "outcome", "agent", "model", "route", "tier",
    "harness", "wave", "start_ev", "end_ev",
}  # fmt: skip

END_OF = {
    "implement": ("task complete", "complete", "IMPLEMENTED"),
    "fix": ("task complete", "complete", "FIXED"),
    "review": ("task review", "approve", "REVIEWED"),
    "merge": ("job land", "landed", "COMPLETED"),
}


def config(*, push: bool = True, gated: bool = True, **fields: Any) -> ProjectConfig:
    gates = {"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")} if gated else {}
    return ProjectConfig(repos={"api": RepoConfig(push=push, gates=gates)}, **fields)


class Estate:
    def __init__(self, tmp_path: Path, cfg: ProjectConfig | None = None) -> None:
        self.claims = make_estate(tmp_path, config=cfg or config(), archive=True)
        self.root = self.claims.root
        self.repo = self.root / "api"
        self.db = self.claims.nodes.db
        self.minute = 0

    def at(self) -> datetime:
        self.minute += 1
        return T0 + timedelta(minutes=self.minute)

    def node(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        *,
        parent: str | None = None,
        deps: tuple[str, ...] = (),
        status: Status | DecisionStatus = Status.COMPLETED,
        **fields: Any,
    ) -> None:
        defaults: dict[str, Any] = {
            "title": node_id,
            "target_repo": "api" if kind == NodeKind.TASK else None,
            "review": False,
            "fix": False,
            "created_at": self.at(),
        }
        self.claims.nodes.save_node(
            Node(id=node_id, kind=kind, status=status, **(defaults | fields))
        )
        if parent is not None:
            self.relate(parent, node_id, RelationType.CONTAINS)
        for dep in deps:
            self.relate(node_id, dep, RelationType.DEPENDS_ON)
        if kind == NodeKind.TASK:
            checked(self.claims.nodes, node_id)

    def relate(self, source: str, target: str, kind: RelationType) -> None:
        self.claims.nodes.add_relation(
            NodeRelation(source_id=source, target_id=target, relation_type=kind)
        )

    def section(self, node_id: str, key: str, content: str) -> None:
        self.claims.nodes.save_section(
            NodeSection(node_id=node_id, section_key=key, ordinal=1, header=key, content=content)
        )

    def log(self, node_id: str, command: str, payload: dict[str, Any]) -> str:
        event = LedgerEvent(
            timestamp=self.at(), actor_id="t", command=command, target_id=node_id, payload=payload
        )
        LedgerRepository(self.db).append(event)
        return f"h{event.id}"

    def start(
        self,
        node_id: str,
        action: str,
        agent: str | None = "agent",
        route: str | None = "standard",
        model: str | None = "sonnet",
        harness: str | None = "claude",
    ) -> str:
        payload = {
            "action": action,
            "agent": agent,
            "from": "X",
            "route": route,
            "model": model,
            "harness": harness,
        }
        return self.log(node_id, "task start", payload)

    def end(self, node_id: str, command: str, event: str | None, to: str) -> str:
        payload = {"from": "X", "to": to} | ({"event": event} if event else {})
        return self.log(node_id, command, payload)

    def done(self, node_id: str, *actions: str) -> None:
        """Each of `actions` run once on `node_id`, ending as it does when it succeeds."""
        for action in actions:
            self.start(node_id, action)
            self.end(node_id, *END_OF[action])

    def lease(
        self,
        node_id: str,
        beat: datetime,
        ttl: int | None,
        status: Status = Status.IMPLEMENTING,
        action: Action = Action.IMPLEMENT,
    ) -> None:
        held = self.claims.nodes.get_node(node_id)
        assert held is not None
        assert isinstance(held.status, Status)
        # A hold that leaves the node where it is (a sync) records no status it came from.
        came_from = held.status if status in IN_STEP else None
        moved = held.model_copy(update={"status": status, "claimed_from": came_from})
        lease = Lease(
            task_id=node_id,
            agent_id="agent",
            session_id="s",
            branch_name=f"tm/{node_id}",
            last_heartbeat=beat,
            ttl_seconds=ttl,
            action=action,
        )
        assert RuntimeRepository(self.db).claim(lease, [], moved, expected=held.status)

    def build(self, now: datetime = NOW) -> dict[str, Any]:
        cache = CacheRepository(self.db)
        assets = self.db.taskmanager_dir / "assets"
        jobs = JobRepository(self.db)
        builder = SnapshotBuilder(self.claims.nodes, RuntimeRepository(self.db), jobs)
        hot = (
            DisplayView(builder, cache, 300),
            BodyRepos(self.claims.nodes, jobs, cache, 300, assets),
        )
        cold = archive_stores(self.root, cache, 300, assets)
        try:
            return build_estate(hot, cold, now)
        finally:
            close_stores(cold)


def sched(doc: dict[str, Any], node_id: str) -> list[list[Any]]:
    return [list(entry) for entry in doc["nodes"][node_id]["sched"]]


def runs_of(doc: dict[str, Any], node_id: str) -> list[dict[str, Any]]:
    return [r for r in doc["runs"] if r["node"] == node_id]


@pytest.fixture
def make(tmp_path: Path) -> Callable[..., Estate]:
    return lambda cfg=None: Estate(tmp_path, cfg)


# -- nodes ------------------------------------------------------------------------------------


def test_nodes_come_from_both_stores_and_only_the_archive_marks_them_archived(
    make: Callable[..., Estate],
) -> None:
    e = make(config(name="Estate Seven"))
    e.node("OLD", NodeKind.SPEC)
    e.node("OLD-P", NodeKind.PLAN, parent="OLD")
    e.node("OLD-T", parent="OLD-P")
    e.node("S", NodeKind.SPEC, status=Status.READY, frontmatter={"land_on": "release/9"})
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("T", parent="P", status=Status.READY, deps=("OLD-T",), branch="feature/t", review=True)
    e.node("U", parent="P", status=Status.READY, deps=("T",))
    archive_spec(e.root, "OLD")

    doc = e.build()

    nodes = doc["nodes"]
    assert set(nodes) == {"OLD", "OLD-P", "OLD-T", "S", "P", "T", "U"}
    assert {i for i, n in nodes.items() if n["archived"]} == {"OLD", "OLD-P", "OLD-T"}
    for node in nodes.values():
        assert set(node) == NODE_FIELDS
    t = nodes["T"]
    assert (t["kind"], t["title"], t["status"], t["parent"], t["repo"]) == (
        "task", "T", "READY", "P", "api",
    )  # fmt: skip
    assert t["deps"] == ["OLD-T"]
    assert t["dependents"] == ["U"]
    assert nodes["OLD-T"]["dependents"] == ["T"]
    assert nodes["P"]["children"] == ["T", "U"]
    assert (t["review"], t["fix"]) == (True, False)
    assert t["branch"] == "feature/t"
    assert nodes["U"]["branch"] == "tm/U"
    assert t["target"] == "release/9"
    assert nodes["OLD-T"]["target"] == "main"
    assert t["rev"] > 0
    assert t["verify_failing"] == 0
    assert t["created"] == (T0 + timedelta(minutes=6)).isoformat()
    assert doc["meta"]["estate"] == project_name(e.root) == "Estate Seven"
    assert doc["meta"]["now"] == NOW.isoformat()


def test_meta_slots_is_the_estates_dispatch_slots(estate: Path) -> None:
    res = CliRunner().invoke(app, ["config", "set", "dispatch.slots", "12", "-C", str(estate)])
    assert res.exit_code == 0, res.output

    with TestClient(create_app(estate)) as client:
        assert client.get("/api/estate").json()["meta"]["slots"] == 12


def test_open_specs_come_first_then_each_group_by_creation(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("DONE-EARLY", NodeKind.SPEC)
    e.node("OPEN-LATE", NodeKind.SPEC, status=Status.READY, created_at=T0 + timedelta(days=2))
    e.node("OPEN-EARLY", NodeKind.SPEC, status=Status.READY, created_at=T0 + timedelta(days=1))
    e.node("ARCHIVED", NodeKind.SPEC, created_at=T0 - timedelta(days=1))
    e.node("DONE-LATE", NodeKind.SPEC, created_at=T0 + timedelta(days=3))
    archive_spec(e.root, "ARCHIVED")

    assert e.build()["meta"]["specs"] == [
        "OPEN-EARLY", "OPEN-LATE", "ARCHIVED", "DONE-EARLY", "DONE-LATE",
    ]  # fmt: skip


def test_a_spec_whose_archive_stopped_half_way_reads_from_the_hot_store(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("OTHER", status=Status.READY)
    e.log("OTHER", "note add", {"number": 1})
    e.node("S", NodeKind.SPEC)
    e.node("T", parent="S")
    e.node("U", parent="S", deps=("T",))
    started = e.start("T", "implement")
    e.end("T", *END_OF["implement"])
    _decision(e, "decision-x", DecisionData(), DecisionStatus.WITHDRAWN)
    e.relate("U", "decision-x", RelationType.DEPENDS_ON)
    e.section("decision-x", "context", "before")
    copy_to_archive(e.root, "S")
    e.section("decision-x", "context", "after")

    doc = e.build()

    assert doc["decisions"][0]["context"] == "after"
    assert doc["nodes"]["U"]["deps"] == ["T"]
    assert doc["nodes"]["T"]["dependents"] == ["U"]
    assert not doc["nodes"]["S"]["archived"]
    assert not doc["nodes"]["T"]["archived"]
    assert [r["id"] for r in doc["runs"]] == [started]


def test_open_findings_and_the_rows_whose_last_run_failed_are_counted(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("T")
    for state in (FindingState.OPEN, FindingState.OPEN, FindingState.CLOSED):
        e.claims.nodes.add_finding(
            Finding(node_id="T", severity=Severity.MINOR, at="a.py:1", breaks="x", state=state)
        )
    rows = []
    for target in ("a.py", "b.py", "c.py", "d.py"):
        row = NodeVerification(
            node_id="T", verification_type=VerificationType.FILE_EXISTS, target_path=target
        )
        e.claims.nodes.add_verification(row)
        rows.append(row)

    def result(row: NodeVerification, passed: bool) -> VerificationRecord:
        return VerificationRecord(
            node_id="T",
            row_key=row.row_key,
            commit_sha="c0ffee",
            on_own_branch=True,
            passed=passed,
            timed_out=False,
            ran_at=e.at(),
            ran_by="t",
        )

    a, b, c, _ = rows
    gone = NodeVerification(
        node_id="T", verification_type=VerificationType.FILE_EXISTS, target_path="gone.py"
    )
    e.claims.nodes.add_verification_results(
        [result(a, True), result(a, False), result(b, False), result(b, True), result(c, False)]
        + [result(gone, False)]
    )

    node = e.build()["nodes"]["T"]

    assert node["findings_open"] == 2
    assert node["verify_failing"] == 2
    assert "verify" not in node


# -- runs -------------------------------------------------------------------------------------


def test_each_run_carries_its_namespaced_ids_round_tier_harness_and_ending_as_written(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("R", status=Status.READY)
    s1 = e.start("R", "implement", agent="a1", route="standard", model="sonnet")
    x1 = e.end("R", "task release", "release", "READY")
    s2 = e.start(
        "R", "implement", agent="a2", route="claude-opus-4", model="claude-opus-4", harness="kiro"
    )
    x2 = e.end("R", "task complete", "complete", "IMPLEMENTED")
    s3 = e.start("R", "review", agent=None, route="strong", model="opus", harness=None)
    x3 = e.end("R", "task review", "reject", "REVIEWED")
    s4 = e.start("R", "merge", agent="a4", route=None, model=None)
    s5 = e.start("R", "merge", agent="a5", route="light", model="haiku")
    x5 = e.end("R", "task reset", None, "READY")

    runs = runs_of(e.build(), "R")

    for run in runs:
        assert set(run) == RUN_FIELDS
    assert [
        (r["id"], r["start_ev"], r["end_ev"], r["step"], r["round"], r["outcome"]) for r in runs
    ] == [
        (s1, s1, x1, "implement", 1, "release"),
        (s2, s2, x2, "implement", 2, "complete"),
        (s3, s3, x3, "review", 1, "reject"),
        (s4, s4, s5, "merge", 1, "superseded"),
        (s5, s5, x5, "merge", 2, "task reset"),
    ]
    assert [(r["agent"], r["model"], r["route"], r["tier"], r["harness"]) for r in runs] == [
        ("a1", "sonnet", "standard", "standard", "claude"),
        ("a2", "claude-opus-4", "claude-opus-4", None, "kiro"),
        (None, "opus", "strong", "strong", None),
        ("a4", None, None, None, "claude"),
        ("a5", "haiku", "light", "light", "claude"),
    ]
    assert runs[0]["start"] == (T0 + timedelta(minutes=2)).isoformat()
    assert runs[0]["end"] == (T0 + timedelta(minutes=3)).isoformat()
    # A superseded run ends where the claim that took over started.
    assert runs[3]["end"] == runs[4]["start"]
    assert all(r["node"] == "R" for r in runs)


def test_an_open_run_is_held_once_its_lease_is_past_the_configured_ttl(
    make: Callable[..., Estate],
) -> None:
    e = make(config(lease_ttl={"implement": 600}))
    for node_id in ("LIVE", "LAPSED"):
        e.node(node_id, status=Status.READY)
        e.start(node_id, "implement")
    # The stored TTL is not what decides: the config's is.
    e.lease("LIVE", NOW - timedelta(seconds=599), ttl=1)
    e.lease("LAPSED", NOW - timedelta(seconds=601), ttl=100_000)

    doc = e.build()

    live, lapsed = runs_of(doc, "LIVE")[0], runs_of(doc, "LAPSED")[0]
    assert (live["outcome"], live["end"], live["end_ev"]) == ("running", None, None)
    assert (lapsed["outcome"], lapsed["end"], lapsed["end_ev"]) == ("held", None, None)
    # Held is still the step in flight.
    assert sched(doc, "LAPSED")[0] == [1, "implement", "running"]


def test_an_open_run_with_no_lease_is_held_once_its_start_is_past_the_ttl(
    make: Callable[..., Estate],
) -> None:
    e = make(config(lease_ttl={"implement": 600}))
    e.node("T", status=Status.READY)
    e.start("T", "implement")
    started = T0 + timedelta(minutes=2)

    assert runs_of(e.build(started + timedelta(seconds=599)), "T")[0]["outcome"] == "running"
    assert runs_of(e.build(started + timedelta(seconds=601)), "T")[0]["outcome"] == "held"


def test_runs_are_ordered_by_time_then_store_then_id(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("B", status=Status.READY)
    e.done("B", "implement")
    e.node("A", NodeKind.SPEC)
    e.node("AT", parent="A")
    e.done("AT", "implement")
    archive_spec(e.root, "A")
    e.done("B", "review")

    doc = e.build()

    assert [(r["node"], r["id"][0]) for r in doc["runs"]] == [
        ("B", "h"), ("AT", "a"), ("B", "h"),
    ]  # fmt: skip
    assert doc["runs"][1]["end_ev"].startswith("a")


# -- waves: past ------------------------------------------------------------------------------


def test_a_finished_step_follows_its_nodes_previous_one_and_each_dependencys_merge(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("P", NodeKind.PLAN, parent="S")
    e.node("D", parent="P")
    e.node("T", parent="P", deps=("D",))
    e.done("D", "implement", "merge")
    e.done("T", "implement", "merge")

    doc = e.build()

    assert sched(doc, "D") == [[1, "implement", "done"], [2, "merge", "done"]]
    assert sched(doc, "T") == [[3, "implement", "done"], [4, "merge", "done"]]
    assert [r["wave"] for r in runs_of(doc, "T")] == [3, 4]
    assert doc["meta"]["wave"] == 5
    assert doc["meta"]["total"] == 5


def test_a_plan_dependency_counts_as_all_its_tasks(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("PA", NodeKind.PLAN, parent="S")
    e.node("A1", parent="PA")
    e.node("A2", parent="PA", deps=("A1",))
    e.node("PB", NodeKind.PLAN, parent="S")
    e.node("X", parent="PB", deps=("PA",))
    e.done("A1", "implement", "merge")
    e.done("A2", "implement", "merge")
    e.done("X", "implement")

    assert sched(e.build(), "X") == [[5, "implement", "done"]]


def test_a_dependency_of_a_container_holds_every_node_under_it(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("PA", NodeKind.PLAN, parent="S")
    e.node("A", parent="PA")
    e.node("PB", NodeKind.PLAN, parent="S", deps=("PA",))
    e.node("B", parent="PB")
    e.done("A", "implement", "merge")
    e.done("B", "implement")

    assert sched(e.build(), "B") == [[3, "implement", "done"]]


def test_an_archived_dependency_counts(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("OLD", NodeKind.SPEC)
    e.node("OLD-P", NodeKind.PLAN, parent="OLD")
    e.node("Z1", parent="OLD-P")
    e.node("Z2", parent="OLD-P", deps=("Z1",))
    e.done("Z1", "implement", "merge")
    e.done("Z2", "implement", "merge")
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("Y", parent="P", status=Status.READY, deps=("Z2",))
    archive_spec(e.root, "OLD")
    e.done("Y", "implement")

    doc = e.build()

    assert sched(doc, "Z2") == [[3, "implement", "done"], [4, "merge", "done"]]
    assert [r["id"][0] for r in runs_of(doc, "Z2")] == ["a", "a"]
    assert sched(doc, "Y")[0] == [5, "implement", "done"]


def test_released_expired_superseded_and_failed_runs_stay_in_the_instance_they_retried(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("P", NodeKind.PLAN, parent="S")
    e.node("R", parent="P")
    e.start("R", "implement")
    e.end("R", "task release", "release", "READY")
    e.start("R", "implement")
    e.end("R", "lease sweep", "expired", "READY")
    e.start("R", "implement")
    e.start("R", "implement")
    e.end("R", "task complete", "complete", "IMPLEMENTED")
    e.start("R", "merge")
    e.end("R", "job land", "own_defect", "REVIEWED")
    e.start("R", "fix")
    e.end("R", "task complete", "complete", "FIXED")
    e.start("R", "merge")
    e.end("R", "job land", "landed", "COMPLETED")

    doc = e.build()

    assert [r["outcome"] for r in runs_of(doc, "R")] == [
        "release", "expired", "superseded", "complete", "own_defect", "complete", "landed",
    ]  # fmt: skip
    assert sched(doc, "R") == [[1, "implement", "done"], [2, "fix", "done"], [3, "merge", "done"]]
    assert [r["wave"] for r in runs_of(doc, "R")] == [1, 1, 1, 1, 3, 2, 3]


def test_a_run_never_retried_is_an_instance_of_its_own_in_the_order_it_ran(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("X", parent="S")
    e.start("X", "implement")
    e.end("X", "task release", "release", "READY")
    e.done("X", "review", "merge")

    doc = e.build()

    assert sched(doc, "X") == [
        [1, "implement", "done"], [2, "review", "done"], [3, "merge", "done"],
    ]  # fmt: skip
    assert [r["wave"] for r in runs_of(doc, "X")] == [1, 2, 3]


def test_every_verdict_is_an_instance_of_its_own(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("V", parent="S")
    e.done("V", "implement", "review", "fix")
    e.start("V", "review")
    e.end("V", "task review", "reject", "REVIEWED")
    e.done("V", "fix", "review", "merge")

    assert [step for _, step, _ in sched(e.build(), "V")] == [
        "implement", "review", "fix", "review", "fix", "review", "merge",
    ]  # fmt: skip


def test_a_container_that_lands_again_after_its_fix_has_two_merges(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.done("S", "merge")
    e.start("S", "review")
    e.end("S", "task review", "reject", "REVIEWED")
    e.done("S", "fix", "merge")

    assert sched(e.build(), "S") == [
        [1, "merge", "done"], [2, "review", "done"], [3, "fix", "done"], [4, "merge", "done"],
    ]  # fmt: skip


def test_a_containers_own_steps_follow_its_childrens_merges_and_land_after_them(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("P", NodeKind.PLAN, parent="S")
    e.node("C1", parent="P")
    e.node("C2", parent="P", deps=("C1",))
    e.done("C1", "implement", "merge")
    e.done("C2", "implement", "merge")
    e.done("P", "merge", "review")
    e.done("S", "merge", "review")

    doc = e.build()

    assert sched(doc, "P") == [[5, "merge", "done"], [6, "review", "done"]]
    # P's review ended before S's merge began, so S's merge runs past it; S still lands after
    # its child's merge, not the review after it.
    assert sched(doc, "S") == [[7, "merge", "done"], [8, "review", "done"]]
    assert doc["nodes"]["P"]["land"] == 5
    assert doc["nodes"]["S"]["land"] == 6
    assert doc["nodes"]["C1"]["land"] is None
    assert doc["meta"]["total"] == 9


# -- waves: now and ahead ---------------------------------------------------------------------


def test_a_running_step_is_now_one_past_the_last_finished_wave(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("D", parent="P")
    e.done("D", "implement", "merge")
    e.node("T", parent="P", status=Status.READY)
    e.start("T", "implement")
    e.lease("T", NOW, ttl=600)

    doc = e.build()

    assert doc["meta"]["wave"] == 3
    assert sched(doc, "T") == [[3, "implement", "running"], [4, "merge", "planned"]]
    assert runs_of(doc, "T")[0]["wave"] == 3


def test_a_step_that_starts_after_another_ends_is_placed_past_its_wave(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("P", NodeKind.PLAN, parent="S")
    e.node("D1", parent="P")
    e.node("D2", parent="P", deps=("D1",))
    e.node("T", parent="P")
    e.done("D1", "implement", "merge")
    e.done("D2", "implement", "merge")
    e.done("T", "implement", "merge")

    doc = e.build()

    assert sched(doc, "D2") == [[3, "implement", "done"], [4, "merge", "done"]]
    assert sched(doc, "T") == [[5, "implement", "done"], [6, "merge", "done"]]
    assert doc["meta"]["wave"] == 7


def test_steps_whose_runs_overlap_share_a_wave(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("A", parent="S")
    e.node("B", parent="S")
    e.start("A", "implement")
    e.start("B", "implement")
    e.end("A", *END_OF["implement"])
    e.end("B", *END_OF["implement"])

    doc = e.build()

    assert sched(doc, "A") == [[1, "implement", "done"]]
    assert sched(doc, "B") == [[1, "implement", "done"]]


def test_a_released_attempt_does_not_start_the_step_that_finished_later(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC)
    e.node("A", parent="S")
    e.node("B", parent="S")
    e.start("A", "implement")
    e.end("A", "task release", "release", "READY")
    e.done("B", "implement")
    e.done("A", "implement")

    doc = e.build()

    assert sched(doc, "B") == [[1, "implement", "done"]]
    assert sched(doc, "A") == [[2, "implement", "done"]]


def test_a_running_steps_later_steps_held_by_a_decision_follow_it(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("D", NodeKind.DECISION, status=DecisionStatus.OPEN)
    e.node("T", parent="P", status=Status.READY, deps=("D",))
    e.start("T", "implement")
    e.lease("T", NOW, ttl=600)

    assert sched(e.build(), "T") == [[1, "implement", "running"], [2, "merge", "planned"]]


def test_a_step_in_flight_the_ledger_never_recorded_still_runs_now(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("T", parent="P", status=Status.READY)
    e.lease("T", NOW, ttl=600)

    doc = e.build()

    assert sched(doc, "T") == [[1, "implement", "running"], [2, "merge", "planned"]]
    assert runs_of(doc, "T") == []


@pytest.mark.parametrize(
    ("status", "before", "outcome", "action"),
    [
        (Status.REVIEWING, Status.IMPLEMENTED, None, Action.REVIEW),
        (Status.FIXING, Status.REVIEWED, Outcome.REJECT, Action.FIX),
        (Status.MERGING, Status.REVIEWED, Outcome.APPROVE, Action.MERGE),
    ],
)
def test_each_kind_of_step_in_flight_runs_now(
    make: Callable[..., Estate],
    status: Status,
    before: Status,
    outcome: Outcome | None,
    action: Action,
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("T", parent="P", status=before, outcome=outcome, review=True, fix=True)
    e.lease("T", NOW, ttl=600, status=status, action=action)

    assert sched(e.build(), "T")[0] == [1, action.value, "running"]


def _waiting_job(e: Estate, node_id: str, kind: JobKind) -> None:
    JobRepository(e.db).create(
        Job(kind=kind, node_id=node_id, repo="api", target="main", state=JobState.NEEDS_AGENT)
    )


def test_a_landing_handed_to_an_agent_runs_now_once(make: Callable[..., Estate]) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("T", parent="P", status=Status.IMPLEMENTED)
    e.start("T", "merge")
    # A job an agent takes over holds a lease with no TTL.
    e.lease("T", NOW, ttl=None, status=Status.MERGING, action=Action.MERGE)
    _waiting_job(e, "T", JobKind.LAND)

    assert sched(e.build(), "T") == [[1, "merge", "running"]]


def test_a_sync_handed_to_an_agent_leaves_every_step_of_the_node_ahead(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("D", NodeKind.DECISION, status=DecisionStatus.OPEN)
    e.node("T", parent="P", status=Status.READY, deps=("D",))
    e.lease("T", NOW, ttl=None, status=Status.READY, action=Action.SYNC)
    _waiting_job(e, "T", JobKind.SYNC)

    assert sched(e.build(), "T") == [
        [1, "sync", "planned"], [2, "implement", "planned"], [3, "merge", "planned"],
    ]  # fmt: skip


def _ready_tasks(e: Estate, count: int, **fields: Any) -> list[str]:
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    ids = [f"T{i}" for i in range(count)]
    for task in ids:
        e.node(task, parent="P", status=Status.READY, **fields)
    return ids


def test_the_total_is_the_optimistic_schedule_at_the_estate_width(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=30)))
    tasks: list[str] = []
    for spec in ("S1", "S2"):
        e.node(spec, NodeKind.SPEC, status=Status.READY)
        for i in range(25):
            e.node(f"{spec}-T{i}", parent=spec, status=Status.READY)
            tasks.append(f"{spec}-T{i}")

    doc = e.build()

    waves = [w for t in tasks for w, _, _ in sched(doc, t)]
    assert len(waves) == 100
    assert max(waves) == 4
    assert max(Counter(waves).values()) == 30
    # The last spec's own merge waits for the last task merge, which is wave 4.
    assert doc["meta"]["total"] == 5
    assert max(sched(doc, spec)[-1][0] for spec in ("S1", "S2")) == 5


def test_simulated_wave_k_is_one_past_the_last_finished_wave_plus_k_minus_one(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=1)))
    e.node("OLD", status=Status.COMPLETED)
    e.done("OLD", "implement", "merge")
    tasks = _ready_tasks(e, 2)

    doc = e.build()

    waves = sorted(w for t in tasks for w, _, _ in sched(doc, t))
    assert doc["meta"]["wave"] == 3
    # One step a wave, from now on.
    assert waves == [3, 4, 5, 6]
    assert {state for t in tasks for _, _, state in sched(doc, t)} == {"planned"}


def test_a_wave_holds_as_many_steps_as_dispatch_slots(make: Callable[..., Estate]) -> None:
    e = make(config(dispatch=DispatchConfig(slots=2)))
    tasks = _ready_tasks(e, 3)
    # Released, it waits for the claim that retries it.
    e.start("T0", "implement")
    e.end("T0", "task release", "release", "READY")

    doc = e.build()

    assert runs_of(doc, "T0")[0]["wave"] == 1
    # Each node's merge comes before a third node's implement, so T2 waits two waves.
    assert [sched(doc, t) for t in tasks] == [
        [[1, "implement", "planned"], [2, "merge", "planned"]],
        [[1, "implement", "planned"], [2, "merge", "planned"]],
        [[3, "implement", "planned"], [4, "merge", "planned"]],
    ]
    assert sched(doc, "P") == [[5, "merge", "planned"]]
    assert doc["nodes"]["P"]["land"] == 5


def test_no_wave_holds_more_steps_with_lease_holders_than_dispatch_slots(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=3)))
    tasks = _ready_tasks(e, 5)
    for task in tasks[:2]:
        e.lease(task, NOW, ttl=600)

    doc = e.build()

    held = Counter(
        at for node in doc["nodes"].values() for at, _, state in node["sched"] if state != "done"
    )
    assert held[doc["meta"]["wave"]] == 3
    assert max(held.values()) == 3


def test_a_landing_parked_for_an_agent_fills_no_slot_of_wave_one(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=2)))
    _ready_tasks(e, 2)
    e.node("M", parent="P", status=Status.IMPLEMENTED)
    e.start("M", "merge")
    e.lease("M", NOW, ttl=None, status=Status.MERGING, action=Action.MERGE)
    _waiting_job(e, "M", JobKind.LAND)

    doc = e.build()

    wave = doc["meta"]["wave"]
    assert sched(doc, "M") == [[wave, "merge", "running"]]
    assert sched(doc, "T0")[0] == [wave, "implement", "planned"]
    assert sched(doc, "T1")[0] == [wave + 1, "implement", "planned"]


def test_simulation_reaches_as_deep_as_there_are_open_steps(make: Callable[..., Estate]) -> None:
    e = make(config(dispatch=DispatchConfig(slots=1)))
    tasks = _ready_tasks(e, 6)

    doc = e.build()

    # Twelve task steps one at a time, past any first depth simulation might stop at.
    assert sorted(w for t in tasks for w, _, _ in sched(doc, t)) == list(range(1, 13))
    assert sched(doc, "P") == [[13, "merge", "planned"]]
    assert sched(doc, "S") == [[14, "merge", "planned"]]
    assert doc["meta"]["total"] == 14


def test_simulation_stops_once_a_wave_schedules_nothing(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=10)))
    _ready_tasks(e, 10)
    depths: list[int] = []
    real = estate.simulate

    def spy(*args: Any, depth: int, **kwargs: Any) -> Any:
        depths.append(depth)
        return real(*args, depth=depth, **kwargs)

    monkeypatch.setattr(estate, "simulate", spy)

    doc = e.build()

    assert depths == [8]
    assert doc["meta"]["total"] == 4


def test_a_reserved_node_is_not_chosen_in_the_first_wave(make: Callable[..., Estate]) -> None:
    e = make(config(dispatch=DispatchConfig(slots=2)))
    _ready_tasks(e, 2)
    RuntimeRepository(e.db).reserve(["T0"], "other", "run", NOW + timedelta(hours=1))

    doc = e.build()

    assert sched(doc, "T0")[0] == [2, "implement", "planned"]
    assert sched(doc, "T1")[0] == [1, "implement", "planned"]


def test_a_step_held_by_a_failing_cached_condition_is_placed_past_the_simulated_waves(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=1)))
    _ready_tasks(e, 2)
    held = e.claims.nodes.add_condition(Condition(node_id="T0", needs="a VPN", command="false"))
    CacheRepository(e.db).put_condition("T0", held.idx, "false", 1)

    doc = e.build()

    assert sched(doc, "T1") == [[1, "implement", "planned"], [2, "merge", "planned"]]
    assert sched(doc, "T0") == [[3, "implement", "planned"], [4, "merge", "planned"]]


def test_steps_in_a_repository_with_no_main_gate_are_never_simulated(
    make: Callable[..., Estate],
) -> None:
    e = make(config(gated=False, dispatch=DispatchConfig(slots=1)))
    tasks = _ready_tasks(e, 2)

    doc = e.build()

    # Each placed by the rule alone, side by side, where one wave of one would serialise them.
    assert [sched(doc, t) for t in tasks] == [
        [[1, "implement", "planned"], [2, "merge", "planned"]],
    ] * 2


def test_a_wave_takes_at_most_five_steps_on_the_configured_strong_models(
    make: Callable[..., Estate],
) -> None:
    e = make(config(models=ModelsConfig(strong=["big"])))
    tasks = _ready_tasks(e, 6, acceptable_models=["big"])

    doc = e.build()

    assert sorted(sched(doc, t)[0][0] for t in tasks) == [1, 1, 1, 1, 1, 2]


def test_a_plan_that_repeats_a_fix_of_open_minor_findings_is_bounded(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node(
        "M",
        parent="P",
        status=Status.REVIEWED,
        outcome=Outcome.APPROVE,
        fix=True,
        review=True,
        on_target=True,
    )
    e.claims.nodes.add_finding(
        Finding(node_id="M", severity=Severity.MINOR, at="a.py:1", breaks="x")
    )

    steps = [step for _, step, _ in sched(e.build(), "M")]

    assert steps[:4] == ["fix", "merge", "fix", "merge"]


def test_a_step_held_by_an_open_decision_is_placed_past_the_last_simulated_wave(
    make: Callable[..., Estate],
) -> None:
    e = make(config(dispatch=DispatchConfig(slots=1)))
    _ready_tasks(e, 1)
    e.node("D", NodeKind.DECISION, status=DecisionStatus.OPEN)
    e.node("H", parent="P", status=Status.READY, deps=("D",))

    doc = e.build()

    assert sched(doc, "T0") == [[1, "implement", "planned"], [2, "merge", "planned"]]
    assert sched(doc, "H") == [[3, "implement", "planned"], [4, "merge", "planned"]]
    # Its container waits on it, so lands after it too.
    assert sched(doc, "P") == [[5, "merge", "planned"]]
    assert doc["meta"]["total"] == 6


# -- files ------------------------------------------------------------------------------------

# A whole-file exclusive key's scopes, as each row lists them.
WHOLE = [["", "exclusive"]]


def row(path: str, fresh: bool) -> list[Any]:
    return [path, fresh, WHOLE]


@pytest.mark.parametrize("push", [True, False])
def test_before_its_code_is_on_its_target_a_file_is_new_when_the_target_tip_lacks_it(
    make: Callable[..., Estate], push: bool
) -> None:
    e = make(config(push=push))
    # Read at `origin/main` where the repository pushes, else at its local `main`.
    if push:
        push_main(e.repo, "landed.txt", "x\n")
    else:
        commit(e.repo, "landed.txt", "x\n", "land")
    e.node("T", status=Status.READY, frontmatter={"declared_files": ["landed.txt", "fresh.txt"]})
    e.node("C", NodeKind.PLAN, status=Status.READY)
    e.node("NO-REPO", status=Status.READY, target_repo=None, frontmatter={"declared_files": ["a"]})

    doc = e.build()

    assert doc["nodes"]["T"]["files"] == [
        row("landed.txt", False),
        row("fresh.txt", True),
        row("T.absent", True),
    ]
    assert doc["nodes"]["C"]["files"] == []
    assert doc["nodes"]["C"]["land"] is None
    assert doc["nodes"]["NO-REPO"]["files"] == [row("a", False), row("NO-REPO.absent", False)]


def test_once_landed_a_file_is_new_when_the_nearest_squash_line_added_it(
    make: Callable[..., Estate],
) -> None:
    e = make()
    (e.repo / "README.md").write_text("changed\n")
    by_plan = commit(e.repo, "x.txt", "x\n", "adds x, changes the readme")
    by_spec = push_main(e.repo, "y.txt", "y\n")
    files = {"declared_files": ["x.txt", "y.txt", "README.md"]}
    e.node("S", NodeKind.SPEC)
    e.section("S", "merge", f"api: landed on main\nsquash: api {by_spec}")
    e.node("P1", NodeKind.PLAN, parent="S")
    e.section("P1", "merge", f"api: landed on main\nsquash: api {by_plan}")
    e.node("P2", NodeKind.PLAN, parent="S")
    e.section("P2", "merge", f"web: landed on main\nsquash: web {by_plan}")
    e.node("ON-P1", parent="P1", merge=Merge.PARENT, frontmatter=files)
    e.node("ON-P2", parent="P2", merge=Merge.PARENT, frontmatter=files)
    e.node("BARE", NodeKind.SPEC)
    e.node("ON-BARE", parent="BARE", frontmatter=files)

    doc = e.build()

    assert doc["nodes"]["ON-P1"]["files"] == [
        row("x.txt", True),
        row("y.txt", False),
        row("README.md", False),
        row("ON-P1.absent", False),
    ]
    # Its plan's line names another repository, so its spec's is the nearest for this one.
    assert doc["nodes"]["ON-P2"]["files"] == [
        row("x.txt", False),
        row("y.txt", True),
        row("README.md", False),
        row("ON-P2.absent", False),
    ]
    # No squash line on its chain: nothing tells what its landing added.
    assert doc["nodes"]["ON-BARE"]["files"] == [
        row("x.txt", False),
        row("y.txt", False),
        row("README.md", False),
        row("ON-BARE.absent", False),
    ]


def test_a_task_landed_on_its_plan_alone_reads_its_files_at_the_target_tip(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    e.node("P", NodeKind.PLAN, parent="S", status=Status.READY)
    e.node("T", parent="P", merge=Merge.PARENT, frontmatter={"declared_files": ["fresh.txt"]})

    assert e.build()["nodes"]["T"]["files"] == [row("fresh.txt", True), row("T.absent", True)]


def _counting(monkeypatch: pytest.MonkeyPatch, fail: bool = False) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    real = subprocess.run

    def run(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        if fail:
            raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_a_second_build_at_the_same_head_runs_no_git_command(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make()
    landed = push_main(e.repo, "x.txt", "x\n")
    e.node("P", NodeKind.PLAN)
    e.section("P", "merge", f"squash: api {landed}")
    e.node("ON", parent="P", frontmatter={"declared_files": ["x.txt"]})
    e.node("OFF", status=Status.READY, frontmatter={"declared_files": ["y.txt"]})
    git(e.repo, "pack-refs", "--all")
    calls = _counting(monkeypatch)

    first = e.build()
    ran = len(calls)
    second = e.build()

    assert ran == 2
    assert all(call["timeout"] == estate.GIT_TIMEOUT == 10 for call in calls)
    assert len(calls) == ran
    assert first["nodes"]["ON"]["files"] == second["nodes"]["ON"]["files"]
    assert first["nodes"]["ON"]["files"] == [row("x.txt", True), row("ON.absent", False)]
    assert first["nodes"]["OFF"]["files"] == second["nodes"]["OFF"]["files"]
    assert first["nodes"]["OFF"]["files"] == [row("y.txt", True), row("OFF.absent", True)]


def test_a_failed_git_read_marks_the_files_changed_stops_that_build_and_is_tried_again_next_build(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    e = make()
    e.node("T", status=Status.READY, frontmatter={"declared_files": ["a.txt", "b.txt"]})
    e.node("P", NodeKind.PLAN)
    e.section("P", "merge", "squash: api 0123456789abcdef")
    e.node("ON", parent="P", frontmatter={"declared_files": ["c.txt"]})
    calls = _counting(monkeypatch, fail=True)

    with caplog.at_level(logging.WARNING, logger=estate.__name__):
        first = e.build()
        files = first["nodes"]["T"]["files"] + first["nodes"]["ON"]["files"]
        ran = len(calls)
        monkeypatch.undo()
        calls = _counting(monkeypatch)
        again = e.build()

    assert files == [
        row("a.txt", False),
        row("b.txt", False),
        row("T.absent", False),
        row("c.txt", False),
        row("ON.absent", False),
    ]
    assert ran == 1
    assert len(calls) >= 1
    assert again["nodes"]["T"]["files"][0][0] == "a.txt"
    assert [r.getMessage().rpartition(" ")[2] for r in caplog.records] == [
        "TimeoutExpired",
        "CalledProcessError",
    ]


def test_a_node_declaring_no_files_reads_no_git(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make()
    e.node("P", NodeKind.PLAN, status=Status.READY)
    calls = _counting(monkeypatch)

    assert e.build()["nodes"]["P"]["files"] == []
    assert calls == []


def test_a_tip_its_files_do_not_hold_is_read_by_git_on_every_build(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make()
    e.node("T", status=Status.READY, frontmatter={"declared_files": ["README.md", "new.txt"]})
    real = estate._resolve
    monkeypatch.setattr(estate, "_resolve", lambda r, ref: real(r, ref) if ref == "HEAD" else None)
    calls = _counting(monkeypatch)

    files = [e.build()["nodes"]["T"]["files"] for _ in range(2)]

    assert files == [[row("README.md", False), row("new.txt", True), row("T.absent", True)]] * 2
    assert len(calls) == 2


def test_a_repository_checked_out_as_a_worktree_is_read_from_its_common_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repos = {
        name: RepoConfig(
            push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}
        )
        for name in ("api", "wt")
    }
    e = Estate(tmp_path, ProjectConfig(repos=repos))
    git(e.repo, "worktree", "add", "-q", "--detach", str(e.root / "wt"), "origin/main")
    e.node(
        "T",
        status=Status.READY,
        target_repo="wt",
        frontmatter={"declared_files": ["README.md", "n"]},
    )
    calls = _counting(monkeypatch)

    first = e.build()["nodes"]["T"]["files"]
    ran = len(calls)
    second = e.build()["nodes"]["T"]["files"]
    again = len(calls)
    monkeypatch.undo()
    commit(e.root / "wt", "w.txt", "w\n", "moves the worktree's own HEAD")
    calls = _counting(monkeypatch)
    e.build()

    assert first == second == [row("README.md", False), row("n", True), row("T.absent", True)]
    assert (ran, again) == (1, 1)
    # Its own HEAD moved, so what it read before is read again.
    assert len(calls) == 1


def test_a_ref_file_it_cannot_read_leaves_the_tip_to_git(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch
) -> None:
    e = make()
    e.node("T", status=Status.READY, frontmatter={"declared_files": ["README.md", "new.txt"]})

    def replaced(*_: Any) -> str:
        raise FileNotFoundError("packed-refs")

    monkeypatch.setattr(estate, "_ref_value", replaced)

    assert e.build()["nodes"]["T"]["files"] == [
        row("README.md", False),
        row("new.txt", True),
        row("T.absent", True),
    ]


# -- decisions --------------------------------------------------------------------------------


def _decision(e: Estate, node_id: str, data: DecisionData, status: DecisionStatus) -> None:
    e.node(
        node_id,
        NodeKind.DECISION,
        status=status,
        title=f"{node_id}?",
        frontmatter={
            "decision": data.model_dump(mode="json"),
            "attachments": [{"asset": "a.png", "caption": "shot"}],
        },
    )


def test_decisions_come_from_both_stores_with_their_holds_and_spec(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("SX", NodeKind.SPEC, status=Status.READY)
    e.node("PX", NodeKind.PLAN, parent="SX", status=Status.READY)
    e.node("SY", NodeKind.SPEC, status=Status.READY)
    e.node("PY", NodeKind.PLAN, parent="SY", status=Status.READY)
    e.node("TY", parent="PY", status=Status.READY)
    options = [
        DecisionOption(key="a", label="Do A", description="why A", recommended=True),
        DecisionOption(key="b", label="Do B"),
    ]
    _decision(e, "decision-open", DecisionData(options=options, subject="TY"), DecisionStatus.OPEN)
    e.section("decision-open", "context", "the context")
    answered_at = T0 + timedelta(days=1)
    answer = DecisionAnswer(
        option="b", text="t", rationale="r", answered_by="owner", answered_at=answered_at
    )
    _decision(
        e,
        "decision-answered",
        DecisionData(options=options, allow_custom=False, answer=answer),
        DecisionStatus.ANSWERED,
    )
    withdrawn = DecisionData(
        withdrawn_reason="moot", withdrawn_by="w", withdrawn_at=answered_at, raised_by="TY"
    )
    _decision(e, "decision-withdrawn", withdrawn, DecisionStatus.WITHDRAWN)
    e.node("TX", parent="PX", status=Status.READY, deps=("decision-open", "decision-answered"))
    e.node("TX2", parent="PX", status=Status.READY, deps=("decision-open",))
    e.node("OLD", NodeKind.SPEC)
    e.node("OLD-T", parent="OLD")
    _decision(e, "decision-old", DecisionData(answer=answer), DecisionStatus.ANSWERED)
    e.relate("OLD-T", "decision-old", RelationType.DEPENDS_ON)
    archive_spec(e.root, "OLD")

    doc = e.build()

    by_id = {d["id"]: d for d in doc["decisions"]}
    assert [d["id"] for d in doc["decisions"]] == [
        "decision-old", "decision-withdrawn", "decision-answered", "decision-open",
    ]  # fmt: skip
    assert by_id["decision-open"] == {
        "id": "decision-open",
        "slug": "open",
        "question": "decision-open?",
        "context": "the context",
        "state": "open",
        "options": [["a", "Do A", "why A", True], ["b", "Do B", "", False]],
        "custom": True,
        "chosen": None,
        "text": "",
        "rationale": "",
        "by": "",
        "at": None,
        "raised": (T0 + timedelta(minutes=6)).isoformat(),
        "withdrawn_reason": "",
        "attachments": [{"asset": "a.png", "caption": "shot"}],
        "holds": ["TX", "TX2"],
        "landing": [],
        "subject": "TY",
        "spec": "SY",
        "previous": None,
    }
    answered = by_id["decision-answered"]
    assert (answered["state"], answered["chosen"], answered["text"], answered["rationale"]) == (
        "answered", "b", "t", "r",
    )  # fmt: skip
    assert (answered["by"], answered["at"], answered["custom"]) == (
        "owner", answered_at.isoformat(), False,
    )  # fmt: skip
    # With no subject, the first node it holds names its spec.
    assert (answered["subject"], answered["holds"], answered["spec"]) == (None, ["TX"], "SX")
    gone = by_id["decision-withdrawn"]
    assert (gone["state"], gone["withdrawn_reason"], gone["by"], gone["at"]) == (
        "withdrawn", "moot", "w", answered_at.isoformat(),
    )  # fmt: skip
    # With no subject, the node that raised it is what it is about.
    assert (gone["subject"], gone["holds"], gone["spec"]) == ("TY", [], "SY")
    old = by_id["decision-old"]
    assert (old["holds"], old["spec"]) == (["OLD-T"], "OLD")
    assert "decision-open" not in doc["nodes"]
    assert doc["nodes"]["TX"]["deps"] == []


def test_a_decision_raised_by_a_session_builds_and_names_no_spec(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("S", NodeKind.SPEC, status=Status.READY)
    _decision(e, "decision-asked", DecisionData(raised_by="sess-1"), DecisionStatus.OPEN)

    [asked] = e.build()["decisions"]

    assert (asked["subject"], asked["spec"]) == ("sess-1", None)


# -- hash and failures ------------------------------------------------------------------------


def test_the_hash_is_stable_for_an_unchanged_estate_and_moves_with_any_part(
    make: Callable[..., Estate],
) -> None:
    e = make()
    e.node("T", status=Status.READY)
    _decision(e, "decision-d", DecisionData(), DecisionStatus.OPEN)

    def digest(now: datetime = NOW) -> str:
        return str(e.build(now)["meta"]["hash"])

    base = digest()
    assert digest() == base
    assert digest(NOW + timedelta(seconds=1)) != base
    e.node("T", status=Status.READY, title="renamed", created_at=T0 + timedelta(minutes=1))
    renamed = digest()
    assert renamed != base
    e.start("T", "implement")
    started = digest()
    assert started != renamed
    e.section("decision-d", "context", "now with context")
    assert digest() != started


def test_a_failed_build_names_the_node_and_logs_no_section_text(
    make: Callable[..., Estate], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    e = make()
    e.node("P", NodeKind.PLAN)
    e.section("P", "merge", "SECRET-MERGE\nsquash: api 0123456789abcdef")
    e.node("T", parent="P", frontmatter={"declared_files": ["a.txt"]})
    _decision(e, "decision-ok", DecisionData(), DecisionStatus.OPEN)
    e.section("decision-ok", "context", "SECRET-CONTEXT")
    _counting(monkeypatch, fail=True)

    with caplog.at_level(logging.DEBUG):
        e.build()
        e.node(
            "decision-bad",
            NodeKind.DECISION,
            status=DecisionStatus.OPEN,
            frontmatter={"decision": {"options": "x"}},
        )
        with pytest.raises(EstateError, match="decision-bad") as raised:
            e.build()
        e.node("decision-bad", NodeKind.DECISION, status=DecisionStatus.OPEN)
        e.node("ODD", status=Status.READY)
        e.start("ODD", "dance")
        with pytest.raises(EstateError, match="ODD"):
            e.build()

    assert caplog.records
    assert "SECRET" not in caplog.text
    assert "SECRET" not in str(raised.value)
