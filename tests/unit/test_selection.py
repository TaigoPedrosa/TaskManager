"""Unit tests for `engine.selection`: the pure rules `Claims`, `tm wave discover` and the wave
simulator all read off a `Snapshot` alone."""

import inspect
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
from support.leases import take_lease
from support.proofs import checked

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lifecycle import LifecycleError
from taskmanager.core.lockscope import lock_domain
from taskmanager.core.models import Condition, FileLock, Job, Lease, Node, NodeRelation
from taskmanager.core.status import (
    Action,
    ConditionStage,
    DecisionStatus,
    JobKind,
    JobState,
    Outcome,
    Status,
)
from taskmanager.db.cache_repo import _command_hash
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import selection
from taskmanager.engine.selection.candidates import Candidate
from taskmanager.engine.selection.select import Selection
from taskmanager.engine.snapshot import SnapshotBuilder, waits_on
from taskmanager.engine.stepgraph import Snapshot

MIGRATION = ["api/migrations/versions/001_add.py"]


class Estate:
    """A `state.db` with nothing else around it: no git, no worktrees -- just enough to build a
    real `Snapshot` and inspect its raw sqlite traffic."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db
        self.nodes = NodeRepository(self.db)
        self.runtime = RuntimeRepository(self.db)
        self.jobs = JobRepository(self.db)
        self.builder = SnapshotBuilder(self.nodes, self.runtime, self.jobs)

    def add(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        parent: str | None = None,
        depends: tuple[str, ...] = (),
        **fields: object,
    ) -> Node:
        fields.setdefault("target_repo", None if kind in (NodeKind.SPEC, NodeKind.PLAN) else "api")
        node = Node.model_validate({"id": node_id, "kind": kind, "title": node_id, **fields})
        self.nodes.save_node(node)
        if parent is not None:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )
        for dep in depends:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=node_id, target_id=dep, relation_type=RelationType.DEPENDS_ON
                )
            )
        if kind == NodeKind.TASK:
            checked(self.nodes, node_id)
        return node

    def lease(
        self, node_id: str, files: tuple[str, ...] = (), age: timedelta = timedelta(0)
    ) -> None:
        domain = lock_domain(self.builder.build(), node_id, Action.IMPLEMENT)
        assert not take_lease(
            self.runtime,
            Lease(
                task_id=node_id,
                agent_id=f"agent-{node_id}",
                session_id="s",
                branch_name=f"tm/{node_id}",
                ttl_seconds=60,
                last_heartbeat=datetime.now(tz=UTC) - age,
            ),
            [FileLock(domain=domain, file_path=f, task_id=node_id) for f in files],
        )

    def job(self, node_id: str, kind: JobKind, state: JobState, repo: str = "api") -> str:
        return self.jobs.create(
            Job(kind=kind, node_id=node_id, repo=repo, target="main", state=state)
        ).id

    def node(self, node_id: str) -> Node:
        found = self.nodes.get_node(node_id)
        assert found is not None
        return found

    def snap(self) -> Snapshot:
        return self.builder.build()


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


@dataclass
class Wave:
    chosen: list[dict[str, object]] = field(default_factory=list)
    held: list[str] = field(default_factory=list)
    waiting_for_slot: int = 0


def wave(
    world: Estate,
    specs: list[str] | None = None,
    size: int = 10,
    max_strong: int = 10,
    exclude: tuple[str, ...] = (),
    hold_merge: tuple[str, ...] = (),
) -> Wave:
    snap = world.snap()
    found, held = selection.candidates(snap, specs)
    result = selection.select(
        found, snap, size, {"strong": max_strong}, exclude, hold_merge, strong=["strong"]
    )
    return Wave([*result.chosen], [*held, *result.held], result.waiting_for_slot)


def chosen(w: Wave) -> list[tuple[object, object]]:
    return [(entry["id"], entry["action"]) for entry in w.chosen]


# -- next_step and candidates ------------------------------------------------------------------


def test_next_step_of_a_ready_task_is_implement(world: Estate) -> None:
    node = world.add("T")
    assert selection.next_step(node, world.snap()) == (Action.IMPLEMENT, "standard")


def test_next_step_of_a_completed_node_is_nothing(world: Estate) -> None:
    node = world.add("T", status=Status.COMPLETED)
    assert selection.next_step(node, world.snap()) == (None, None)


def test_a_node_the_lifecycle_cannot_read_is_held_and_its_siblings_are_still_chosen(
    world: Estate,
) -> None:
    """A shape this corrupt never survives `Node`'s own validation, so nothing stored can
    reproduce it; `candidates`' injected `next_step` (what `Claims.next_step`, patched or not,
    plugs in for `discover`) is the only way to raise it here."""
    world.add("BAD")
    world.add("OK")

    def unreadable(node: Node, snap: Snapshot) -> tuple[Action | None, str | None]:
        if node.id == "BAD":
            raise LifecycleError("REVIEWED with no outcome")
        return selection.next_step(node, snap)

    found, held = selection.candidates(world.snap(), None, next_step=unreadable)
    result = selection.select(found, world.snap(), 10, {"strong": 10}, strong=["strong"])
    assert [(e["id"], e["action"]) for e in result.chosen] == [("OK", "implement")]
    assert held == ["BAD: REVIEWED with no outcome"]


# -- blocked_reason, everything but a condition ------------------------------------------------


def test_blocked_reason_of_a_completed_node_is_that_it_has_no_next_action(world: Estate) -> None:
    node = world.add("T", status=Status.COMPLETED)
    assert selection.blocked_reason(node, world.snap(), None) == "COMPLETED has no next action"


def test_blocked_reason_waits_on_an_unsatisfied_edge(world: Estate) -> None:
    world.add("D")
    node = world.add("T", depends=("D",))
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.IMPLEMENT) == "waits on D"


def test_blocked_reason_waits_on_an_open_decision(world: Estate) -> None:
    world.add("Q", NodeKind.DECISION, status=DecisionStatus.OPEN)
    node = world.add("T", depends=("Q",))
    snap = world.snap()
    reason = selection.blocked_reason(node, snap, Action.IMPLEMENT)
    assert reason == "awaiting decision Q"


def test_blocked_reason_sees_a_lease_another_session_holds(world: Estate) -> None:
    node = world.add("T")
    world.lease("T")
    reason = selection.blocked_reason(node, world.snap(), Action.IMPLEMENT)
    assert reason == f"held by agent-{node.id}"


def test_blocked_reason_sees_a_live_landing_job(world: Estate) -> None:
    node = world.add("T", status=Status.MERGING, claimed_from=Status.REVIEWED)
    job_id = world.job("T", JobKind.LAND, JobState.RUNNING)
    reason = selection.blocked_reason(node, world.snap(), Action.MERGE)
    assert reason == f"landing job {job_id} is running"


def test_blocked_reason_needs_a_target_repo_to_implement(world: Estate) -> None:
    node = world.add("T", target_repo=None)
    assert selection.blocked_reason(node, world.snap(), Action.IMPLEMENT) == (
        "no target_repo: a task is cut and landed in its target repository"
    )


def test_blocked_reason_sees_declared_files_another_lease_locks(world: Estate) -> None:
    node = world.add("T", frontmatter={"declared_files": ["api/app.py"]})
    world.add("OTHER", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    world.lease("OTHER", files=("api:api/app.py",))
    reason = selection.blocked_reason(node, world.snap(), Action.IMPLEMENT)
    assert reason is not None and "declared files locked" in reason


APP = {"declared_files": ["api/app.py"]}


@pytest.mark.parametrize(
    "holder",
    [
        pytest.param({"status": Status.IMPLEMENTED}, id="implemented"),
        pytest.param({"status": Status.REVIEWED, "outcome": Outcome.APPROVE}, id="approved"),
        pytest.param({"status": Status.FIXED, "fix_for": Outcome.REJECT}, id="fixed"),
        pytest.param(
            {"status": Status.MERGING, "claimed_from": Status.REVIEWED, "outcome": Outcome.APPROVE},
            id="landing",
        ),
        pytest.param({"status": Status.FAILED}, id="failed"),
    ],
)
def test_an_implement_waits_until_a_started_node_declaring_its_file_lands(
    world: Estate, holder: dict[str, object]
) -> None:
    world.add("A", frontmatter=APP, **holder)
    node = world.add("B", frontmatter=APP)
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.IMPLEMENT) == (
        "declared files wait on A to land"
    )
    assert waits_on(snap, node) == (["A"], [])


@pytest.mark.parametrize(
    ("holder", "waiter"),
    [
        pytest.param({"status": Status.COMPLETED}, APP, id="holder-landed"),
        pytest.param({"status": Status.LANDED}, APP, id="holder-landed-review-owed"),
        pytest.param({"status": Status.READY}, APP, id="holder-not-started"),
        pytest.param({"status": Status.ABANDONED}, APP, id="holder-set-aside"),
        pytest.param({"status": Status.IMPLEMENTED, "target_repo": "web"}, APP, id="other-repo"),
        pytest.param(
            {"status": Status.IMPLEMENTED},
            {"declared_files": ["api/other.py"]},
            id="disjoint-files",
        ),
        pytest.param({"status": Status.IMPLEMENTED}, {}, id="waiter-declares-nothing"),
    ],
)
def test_an_implement_does_not_wait_on_a_file_holder_whose_change_cannot_be_missed(
    world: Estate, holder: dict[str, object], waiter: dict[str, object]
) -> None:
    world.add("A", frontmatter=APP, **holder)
    node = world.add("B", frontmatter=waiter)
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.IMPLEMENT) is None
    assert waits_on(snap, node) == ([], [])


def test_a_started_node_waits_on_no_file_holder_for_its_later_steps(world: Estate) -> None:
    world.add("A", status=Status.IMPLEMENTED, frontmatter=APP)
    node = world.add("B", status=Status.IMPLEMENTED, frontmatter=APP)
    snap = world.snap()
    assert selection.blocked_reason(node, snap, Action.REVIEW) is None
    assert waits_on(snap, node) == ([], [])


def test_a_file_holders_plan_is_not_a_holder_of_its_own(world: Estate) -> None:
    world.add("P", kind=NodeKind.PLAN, status=Status.IMPLEMENTED)
    world.add("A", parent="P", status=Status.IMPLEMENTED, frontmatter=APP)
    node = world.add("B", frontmatter=APP)
    assert waits_on(world.snap(), node) == (["A"], [])


def test_a_file_holder_the_implement_also_depends_on_is_named_once(world: Estate) -> None:
    world.add("A", status=Status.IMPLEMENTED, frontmatter=APP)
    node = world.add("B", depends=("A",), frontmatter=APP)
    assert waits_on(world.snap(), node) == (["A"], [])


def test_a_wave_holds_the_implement_and_offers_the_file_holders_review(world: Estate) -> None:
    world.add("A", status=Status.IMPLEMENTED, frontmatter=APP)
    world.add("B", frontmatter=APP)
    w = wave(world)
    assert chosen(w) == [("A", "review")]
    assert "B: declared files wait on A to land" in w.held


# -- _condition_reason_cached: the cached check a simulated wave stands in for a live one --------


def test_blocked_reason_sees_a_cached_landing_condition_ahead_of_a_merge(world: Estate) -> None:
    node = world.add("T", status=Status.MERGING, claimed_from=Status.REVIEWED)
    condition = world.nodes.add_condition(
        Condition(node_id="T", needs="deploy", command="false", stage=ConditionStage.LANDING)
    )
    cache = {("T", condition.idx): (_command_hash("false"), 1)}
    reason = selection.blocked_reason(node, world.snap(), Action.MERGE, cached_conditions=cache)
    assert reason == "condition unmet: deploy"


def test_blocked_reason_ignores_a_cached_result_of_a_since_edited_command(world: Estate) -> None:
    node = world.add("T")
    condition = world.nodes.add_condition(
        Condition(node_id="T", needs="flag", command="test -f present", stage=ConditionStage.CLAIM)
    )
    stale = {("T", condition.idx): (_command_hash("test -f gone"), 1)}
    reason = selection.blocked_reason(node, world.snap(), Action.IMPLEMENT, cached_conditions=stale)
    assert reason is None


# -- select: migration chain, file overlap, strong slots, exclude, hold_merge -------------------


def test_a_migration_writer_holds_its_repository_chain_until_it_lands_on_main(
    world: Estate,
) -> None:
    world.add("A", status=Status.IMPLEMENTED, frontmatter={"declared_files": MIGRATION})
    world.add("B", frontmatter={"declared_files": ["api/migrations/versions/002_more.py"]})
    world.add("C", frontmatter={"declared_files": ["api/app.py"]})
    w = wave(world)
    assert chosen(w) == [("A", "review"), ("C", "implement")]
    assert "B: api migration chain held by A" in w.held


def test_slots_strong_slots_exclusions_and_file_overlap_shape_the_wave(world: Estate) -> None:
    world.add("T1", frontmatter={"declared_files": ["api/a.py"]}, priority=90)
    world.add("T2", frontmatter={"declared_files": ["api/a.py"]}, priority=80)
    world.add("T3", acceptable_models=["strong"], priority=70)
    world.add("T4", priority=60)
    world.add("T5", priority=50)
    world.add("T6", priority=40)

    w = wave(world, size=2, max_strong=0, exclude=("T4",))

    assert chosen(w) == [("T1", "implement"), ("T5", "implement")]
    assert "T2: declared_files overlap T1" in w.held
    assert "T3: no free strong-model slot" in w.held
    assert "T4: excluded by args" in w.held
    assert w.waiting_for_slot == 1


def test_a_held_merge_is_skipped_while_the_same_nodes_other_steps_are_offered(
    world: Estate,
) -> None:
    world.add("T1", status=Status.REVIEWED, outcome=Outcome.APPROVE)
    world.add("T2", status=Status.IMPLEMENTED)

    w = wave(world, hold_merge=("T1", "T2"))

    assert chosen(w) == [("T2", "review")]
    assert "T1: merge held by the dispatcher" in w.held


# -- no SQL statement -----------------------------------------------------------------------------


def test_candidates_and_select_issue_no_sql_statement(world: Estate) -> None:
    world.add("A", status=Status.IMPLEMENTED, frontmatter={"declared_files": MIGRATION})
    world.add("B", frontmatter={"declared_files": ["api/migrations/versions/002_more.py"]})
    world.add("C", frontmatter={"declared_files": ["api/app.py"]})
    snap = world.snap()

    calls: list[str] = []
    with world.db.get_state_connection() as conn:
        pass
    conn.set_trace_callback(calls.append)
    try:
        found, held = selection.candidates(snap, None)
        selection.select(found, snap, 10, {"strong": 10}, strong=["strong"])
    finally:
        conn.set_trace_callback(None)

    assert calls == []
    assert held == []


def test_select_type_is_the_advertised_one(world: Estate) -> None:
    result = selection.select([], world.snap(), 1, {"strong": 1}, strong=["strong"])
    assert isinstance(result, Selection)
    assert result == Selection(chosen=[], held=[], waiting_for_slot=0)


def test_candidate_carries_the_node_its_action_model_job_and_repos() -> None:
    node = Node(id="T", kind=NodeKind.TASK, title="T")
    cand = Candidate(node, Action.IMPLEMENT, "sonnet", None, ["api"])
    assert (cand.node, cand.action, cand.model, cand.job, cand.repos) == (
        node,
        Action.IMPLEMENT,
        "sonnet",
        None,
        ["api"],
    )


def test_select_counts_only_the_refs_its_caller_names_as_strong(world: Estate) -> None:
    world.add("T1", acceptable_models=["big"], priority=90)
    world.add("T2", acceptable_models=["strong"], priority=80)
    snap = world.snap()
    found, _ = selection.candidates(snap, None)
    result = selection.select(found, snap, 10, {"strong": 0}, strong=["big"])
    assert [e["id"] for e in result.chosen] == ["T2"]
    assert result.held == ["T1: no free strong-model slot"]


def test_select_takes_strong_from_its_caller_by_keyword_with_no_default() -> None:
    param = inspect.signature(selection.select).parameters["strong"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty


@pytest.mark.parametrize(
    ("held", "pending", "expected"),
    [
        ([], [], (4, 2)),
        (["standard"], [], (3, 2)),
        ([], [None], (3, 2)),
        (["opus"], [], (3, 1)),
        ([], ["opus"], (3, 1)),
        (["opus", "standard", None], ["opus", "light"], (-1, 0)),
        (["opus", "opus"], ["opus", "standard"], (0, -1)),
    ],
)
def test_free_width_counts_held_and_pending_against_both_caps_unfloored(
    held: list[str | None], pending: list[str | None], expected: tuple[int, int]
) -> None:
    free, tier_free = selection.free_width(4, {"strong": 2}, held, pending, {"opus"})
    assert (free, tier_free["strong"]) == expected
