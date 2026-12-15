from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from support.leases import take_lease

from taskmanager.core import lifecycle
from taskmanager.core.display import Facts
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.lifecycle import Cycle
from taskmanager.core.lockscope import LockKey, lock_domain
from taskmanager.core.models import (
    FileLock,
    Finding,
    Job,
    Lease,
    Node,
    NodeRelation,
    NodeVerification,
)
from taskmanager.core.status import (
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
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.snapshot import (
    SnapshotBuilder,
    apply_cycle,
    cycle_in,
    cycle_of,
    waits_on,
)


class Estate:
    def __init__(self, db: DatabaseManager) -> None:
        self.nodes = NodeRepository(db)
        self.runtime = RuntimeRepository(db)
        self.jobs = JobRepository(db)
        self.builder = SnapshotBuilder(self.nodes, self.runtime, self.jobs)

    def add(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        parent: str | None = None,
        **fields: object,
    ) -> None:
        self.nodes.save_node(
            Node.model_validate({"id": node_id, "kind": kind, "title": node_id, **fields})
        )
        if parent is not None:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )

    def depend(self, dependent: str, dependency: str) -> None:
        self.nodes.add_relation(
            NodeRelation(
                source_id=dependent, target_id=dependency, relation_type=RelationType.DEPENDS_ON
            )
        )

    def lease(
        self, node_id: str, age: timedelta = timedelta(0), files: tuple[str, ...] = ()
    ) -> None:
        domain = lock_domain(self.builder.build(), node_id, Action.IMPLEMENT)
        assert not take_lease(
            self.runtime,
            Lease(
                task_id=node_id,
                agent_id="a",
                session_id="s",
                branch_name=f"tm/{node_id}",
                ttl_seconds=60,
                last_heartbeat=datetime.now(tz=UTC) - age,
            ),
            [FileLock(domain=domain, file_path=f, task_id=node_id) for f in files],
        )

    def job(self, node_id: str, kind: JobKind, state: JobState) -> None:
        self.jobs.create(Job(kind=kind, node_id=node_id, repo="core", target="main", state=state))

    def facts(self, node_id: str) -> Facts:
        return self.builder.facts(node_id, self.builder.build())


@pytest.fixture
def world(memory_estate: DatabaseManager) -> Estate:
    return Estate(memory_estate)


def test_a_snapshot_carries_every_node_its_parent_and_every_edge(world: Estate) -> None:
    world.add("S", NodeKind.SPEC, status=Status.READY)
    world.add("P", NodeKind.PLAN, parent="S", status=Status.READY, review=True, fix=True)
    world.add(
        "T1",
        parent="P",
        status=Status.IMPLEMENTED,
        merge=Merge.PARENT,
        fix=False,
        target_repo="core",
    )
    world.add("T2", parent="P", status=Status.READY)
    world.depend("T2", "T1")
    snap = world.builder.build()
    assert set(snap.nodes) == {"S", "P", "T1", "T2"}
    assert snap.edges == [("T2", "T1")]
    t1 = snap.nodes["T1"]
    assert (t1.parent, t1.kind, t1.merge, t1.status, t1.review, t1.fix, t1.repo) == (
        "P",
        NodeKind.TASK,
        Merge.PARENT,
        Status.IMPLEMENTED,
        True,
        False,
        "core",
    )
    assert (snap.nodes["P"].review, snap.nodes["S"].review, snap.nodes["S"].parent) == (
        True,
        True,
        None,
    )


@pytest.mark.parametrize(
    ("kind", "stored", "read"),
    [
        (NodeKind.TASK, Status.FAILED, Status.FAILED),
        (NodeKind.DECISION, DecisionStatus.OPEN, DecisionStatus.OPEN),
    ],
)
def test_a_snapshot_reads_every_stored_status_in_the_new_vocabulary(
    world: Estate, kind: NodeKind, stored: str, read: str
) -> None:
    world.add("N", kind, status=stored)
    assert world.builder.build().nodes["N"].status == read


@pytest.mark.parametrize(
    ("files", "migrates"),
    [
        (["core/src/app/models.py"], False),
        (["core/migrations/versions/0007_add_x.py"], True),
    ],
)
def test_a_node_declaring_a_migration_file_writes_a_migration(
    world: Estate, files: list[str], migrates: bool
) -> None:
    world.add("T", frontmatter={"declared_files": files})
    assert world.builder.build().nodes["T"].writes_migration is migrates


@pytest.mark.parametrize(
    ("command", "literal"),
    [
        ("git -C core show origin/main:app.py | grep -q x", True),
        ('git -C core show "$TM_VERIFY_REF":app.py | grep -q x', False),
        ('git -C core show "${TM_VERIFY_REF:-origin/main}":app.py | grep -q x', False),
        (
            'git -C core show "${TM_VERIFY_REF:-origin/main}":a.py && git -C core log origin/main',
            True,
        ),
        ('git -C core show "${OTHER_REF:-origin/main}":app.py | grep -q x', True),
        ("git diff origin/main...HEAD --quiet", True),
        ("git diff refs/remotes/origin/main..HEAD --quiet", True),
        ("git diff origin/maintenance...HEAD --quiet", False),
        ("git diff origin/main-v2 --quiet", False),
        ("git diff origin/mainline --quiet", False),
        ("git diff origin/main/x --quiet", False),
        ("git diff fororigin/main --quiet", False),
    ],
    ids=[
        "literal",
        "variable",
        "variable-defaulting-to-it",
        "default-and-literal",
        "other-var",
        "three-dot-range",
        "full-ref-name",
        "longer-name",
        "dash-suffix",
        "word-suffix",
        "slash-suffix",
        "word-prefix",
    ],
)
def test_a_test_command_naming_origin_main_is_flagged(
    world: Estate, command: str, literal: bool
) -> None:
    world.add("T")
    world.nodes.add_verification(
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="check",
            expected_pattern=command,
        )
    )
    assert world.builder.build().nodes["T"].literal_origin_main is literal


@pytest.mark.parametrize(
    ("arrange", "busy"),
    [
        (lambda e: None, False),
        (lambda e: e.lease("T"), True),
        (lambda e: e.lease("T", age=timedelta(hours=1)), False),
        (lambda e: e.job("T", JobKind.LAND, JobState.RUNNING), True),
        (lambda e: e.job("T", JobKind.LAND, JobState.NEEDS_AGENT), True),
        (lambda e: e.job("T", JobKind.LAND, JobState.SUCCEEDED), False),
        (lambda e: e.job("T", JobKind.SYNC, JobState.OWN_DEFECT), False),
    ],
    ids=[
        "idle",
        "live-lease",
        "expired-lease",
        "running-job",
        "job-waiting-for-agent",
        "finished-job",
        "failed-job",
    ],
)
def test_a_node_is_busy_while_it_holds_a_live_lease_or_an_unfinished_job(
    world: Estate, arrange: Callable[[Estate], object], busy: bool
) -> None:
    world.add("T")
    arrange(world)
    assert world.builder.build().nodes["T"].busy is busy


def test_a_cycle_carries_the_stored_lifecycle_fields() -> None:
    node = Node(
        id="P",
        kind=NodeKind.PLAN,
        title="p",
        status=Status.REVIEWED,
        review=True,
        fix=True,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        claimed_from=None,
        review_cycles=2,
        merge_attempts=1,
        step_failures=1,
    )
    assert cycle_of(node, False, []) == Cycle(
        status=Status.REVIEWED,
        container=True,
        review=True,
        fix=True,
        outcome=Outcome.REJECT,
        fix_for=Outcome.REJECT,
        review_cycles=2,
        merge_attempts=1,
        step_failures=1,
    )


def test_a_cycle_carries_where_a_failed_node_resumes_and_its_investigation_count() -> None:
    node = Node(
        id="T",
        kind=NodeKind.TASK,
        title="t",
        status=Status.FAILED,
        outcome=Outcome.MERGE_FAILED,
        investigations=2,
        resume_at=Status.REVIEWED,
    )
    cycle = cycle_of(node, False, [])
    assert (cycle.investigations, cycle.resume_at) == (2, Status.REVIEWED)


@pytest.mark.parametrize(
    ("severity", "state", "minors"),
    [
        (Severity.MINOR, FindingState.OPEN, True),
        (Severity.MINOR, FindingState.CLOSED, False),
        (Severity.MINOR, FindingState.DISPUTED, False),
        (Severity.BLOCKING, FindingState.OPEN, False),
    ],
)
def test_a_cycle_owes_a_minor_fix_only_for_an_open_minor_finding(
    world: Estate, severity: Severity, state: FindingState, minors: bool
) -> None:
    world.add("T", status=Status.READY)
    node = world.nodes.get_node("T")
    assert node is not None
    finding = Finding(node_id="T", severity=severity, at="a.py:1", breaks="x", state=state)
    assert cycle_of(node, False, [finding]).minors is minors


def test_the_bulk_snapshot_and_the_per_node_builder_read_the_same_findings(world: Estate) -> None:
    world.add("T", status=Status.READY)
    world.add("U", status=Status.READY)
    world.nodes.add_finding(Finding(node_id="T", severity=Severity.MINOR, at="a.py:1", breaks="x"))
    snap = world.builder.build()
    for node_id, minors in (("T", True), ("U", False)):
        node = world.nodes.get_node(node_id)
        assert node is not None
        assert cycle_in(snap, node).minors is minors
        assert world.builder.cycle(node).minors is minors


def test_applying_a_cycle_round_trips_through_storage(world: Estate) -> None:
    world.add("T", status=Status.READY)
    node = world.nodes.get_node("T")
    assert node is not None
    moved = Cycle(status=Status.IMPLEMENTING, claimed_from=Status.READY, step_failures=2)
    world.nodes.save_node(apply_cycle(node, moved))
    stored = world.nodes.get_node("T")
    assert stored is not None and cycle_of(stored, False, []) == moved


@pytest.mark.parametrize(
    "moved",
    [
        Cycle(status=Status.FAILED, outcome=Outcome.REJECT, resume_at=Status.REVIEWED),
        Cycle(
            status=Status.INVESTIGATING,
            claimed_from=Status.FAILED,
            outcome=Outcome.MERGE_FAILED,
            investigations=2,
            resume_at=Status.LANDED,
        ),
        Cycle(status=Status.FAILED, investigations=3),
    ],
)
def test_an_investigation_round_trips_through_storage(world: Estate, moved: Cycle) -> None:
    world.add("T", status=Status.READY)
    node = world.nodes.get_node("T")
    assert node is not None
    world.nodes.save_node(apply_cycle(node, moved))
    stored = world.nodes.get_node("T")
    assert stored is not None and cycle_of(stored, False, []) == moved
    bulk = world.builder.build().graph_data().nodes["T"]
    assert cycle_of(bulk, False, []) == moved


def test_a_stale_read_saved_with_keep_cycle_never_writes_the_investigation_back(
    world: Estate,
) -> None:
    world.add("T", status=Status.READY)
    stale = world.nodes.get_node("T")
    assert stale is not None
    world.nodes.save_node(
        apply_cycle(stale, Cycle(status=Status.FAILED, investigations=2, resume_at=Status.FIXED))
    )

    world.nodes.save_node(stale.model_copy(update={"title": "renamed"}), keep_cycle=True)

    stored = world.nodes.get_node("T")
    assert stored is not None
    assert (stored.title, stored.investigations, stored.resume_at) == ("renamed", 2, Status.FIXED)


_RESUMABLE_FAILURE = Cycle(
    status=Status.FAILED, outcome=Outcome.REJECT, investigations=2, resume_at=Status.REVIEWED
)


@pytest.mark.parametrize(
    "leave",
    [
        lifecycle.defer,
        lifecycle.abandon,
        lambda c: lifecycle.reopen(c, False),
    ],
    ids=["defer", "abandon", "reopen"],
)
def test_a_move_out_of_failed_stores_a_node_with_no_resume_at(
    leave: Callable[[Cycle], Cycle],
) -> None:
    failed = Node(id="T", kind=NodeKind.TASK, title="t", status=Status.FAILED)
    stored = apply_cycle(failed, leave(_RESUMABLE_FAILURE)).checked()
    assert stored.resume_at is None


def test_a_reopened_failure_keeps_its_investigation_count() -> None:
    assert lifecycle.reopen(_RESUMABLE_FAILURE, False).investigations == 2


def test_a_claim_writes_the_investigation_with_the_status_it_claims(world: Estate) -> None:
    # Stored apart from what the claim carries, so a claim that skips either column shows.
    world.add("T", status=Status.FAILED, outcome=Outcome.REJECT, resume_at=Status.FIXED)
    failed = world.nodes.get_node("T")
    assert failed is not None
    claimed = apply_cycle(
        failed,
        Cycle(
            status=Status.INVESTIGATING,
            claimed_from=Status.FAILED,
            outcome=Outcome.REJECT,
            investigations=2,
            resume_at=Status.REVIEWED,
        ),
    )
    lease = Lease(
        task_id="T", agent_id="a", session_id="s", branch_name="tm/T", action="investigate"
    )

    assert world.runtime.claim(lease, [], claimed)

    stored = world.nodes.get_node("T")
    assert stored is not None
    assert (stored.status, stored.claimed_from) == (Status.INVESTIGATING, Status.FAILED)
    assert (stored.investigations, stored.resume_at) == (2, Status.REVIEWED)
    held = world.runtime.get_lease("T")
    assert held is not None and held.action == "investigate"


def test_a_claim_stores_no_resume_at_on_a_step_but_an_investigation(world: Estate) -> None:
    world.add("T", status=Status.READY)
    ready = world.nodes.get_node("T")
    assert ready is not None
    # model_copy skips the validators, as apply_cycle does.
    claimed = ready.model_copy(
        update={
            "status": Status.IMPLEMENTING,
            "claimed_from": Status.READY,
            "resume_at": Status.REVIEWED,
        }
    )
    lease = Lease(task_id="T", agent_id="a", session_id="s", branch_name="tm/T", action="implement")

    assert world.runtime.claim(lease, [], claimed)

    with world.nodes.db.get_state_connection() as conn:
        row = conn.execute("SELECT resume_at FROM nodes WHERE id = 'T'").fetchone()
    assert row == (None,)


def test_facts_of_an_idle_ready_task_are_all_clear(world: Estate) -> None:
    world.add("T", status=Status.READY)
    assert world.facts("T") == Facts()


@pytest.mark.parametrize(
    ("age", "lease"), [(timedelta(0), "live"), (timedelta(hours=1), "expired")]
)
def test_facts_tell_a_live_lease_from_an_expired_one(
    world: Estate, age: timedelta, lease: str
) -> None:
    world.add("T", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    world.lease("T", age=age)
    assert world.facts("T").lease == lease


def test_facts_see_a_landing_job_waiting_for_an_agent(world: Estate) -> None:
    world.add("T", status=Status.MERGING, claimed_from=Status.REVIEWED)
    world.job("T", JobKind.LAND, JobState.NEEDS_AGENT)
    assert world.facts("T").job_needs_agent is True


@pytest.mark.parametrize(
    ("decision_status", "open_decision"),
    [
        (DecisionStatus.OPEN, True),
        (DecisionStatus.ANSWERED, False),
        (DecisionStatus.WITHDRAWN, False),
    ],
)
def test_facts_see_an_open_decision_on_the_node_or_any_ancestor(
    world: Estate, decision_status: DecisionStatus, open_decision: bool
) -> None:
    world.add("P", NodeKind.PLAN, status=Status.READY)
    world.add("T", parent="P", status=Status.READY)
    world.add("D1", NodeKind.DECISION, status=decision_status)
    world.depend("P", "D1")
    assert world.facts("T").open_decision is open_decision
    assert world.facts("T").unsatisfied_edge is False


@pytest.mark.parametrize(
    ("dependency_status", "unsatisfied"),
    [
        (Status.READY, True),
        (Status.MERGING, True),
        (Status.FAILED, True),
        (Status.COMPLETED, False),
        (Status.SUPERSEDED, False),
    ],
)
def test_facts_see_an_unsatisfied_edge_own_or_inherited(
    world: Estate, dependency_status: Status, unsatisfied: bool
) -> None:
    world.add("P", NodeKind.PLAN, status=Status.READY)
    world.add("T", parent="P", status=Status.READY)
    claimed_from = Status.IMPLEMENTED if dependency_status == Status.MERGING else None
    world.add("Y", status=dependency_status, claimed_from=claimed_from)
    world.add("Z", status=dependency_status, claimed_from=claimed_from)
    world.depend("T", "Y")
    world.depend("P", "Z")
    assert world.facts("T").unsatisfied_edge is unsatisfied
    assert world.facts("P").unsatisfied_edge is unsatisfied


@pytest.mark.parametrize(
    ("state", "pending"),
    [
        (JobState.RUNNING, True),
        (JobState.NEEDS_AGENT, True),
        (JobState.SUCCEEDED, False),
    ],
)
def test_facts_see_a_sync_the_claim_waits_on(world: Estate, state: JobState, pending: bool) -> None:
    world.add("T", status=Status.READY)
    world.job("T", JobKind.SYNC, state)
    assert world.facts("T").sync_pending is pending


@pytest.mark.parametrize(
    ("status", "locked"),
    [
        (Status.READY, True),
        (Status.REVIEWED, True),
        (Status.IMPLEMENTED, False),
        (Status.FIXED, False),
    ],
)
def test_facts_see_a_declared_file_locked_only_when_the_next_action_locks_files(
    world: Estate, status: Status, locked: bool
) -> None:
    world.add(
        "T",
        status=status,
        outcome=Outcome.REJECT if status in (Status.REVIEWED, Status.FIXED) else None,
        fix_for=Outcome.REJECT if status == Status.FIXED else None,
        frontmatter={"declared_files": ["a.py"]},
    )
    world.add("OTHER", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    world.lease("OTHER", files=(":a.py",))
    assert world.facts("T").files_locked is locked


def keys(locked: list[LockKey]) -> list[str]:
    return [str(k.key) for k in locked]


def test_a_container_declaring_no_files_locks_its_descendants_files(world: Estate) -> None:
    world.add("P", NodeKind.PLAN, status=Status.READY)
    world.add("T1", parent="P", target_repo="api", frontmatter={"declared_files": ["a.py", "b.py"]})
    world.add("T2", parent="P", target_repo="api", frontmatter={"declared_files": ["b.py", "c.py"]})
    snap = world.builder.build()
    assert keys(world.builder.lock_set("P", snap)) == ["api:a.py", "api:b.py", "api:c.py"]
    world.add("Q", NodeKind.PLAN, status=Status.READY, frontmatter={"declared_files": ["q.py"]})
    assert keys(world.builder.lock_set("Q", world.builder.build())) == [":q.py"]


def test_a_container_locks_each_descendants_files_under_its_own_repository(
    world: Estate,
) -> None:
    """A container spanning two repositories: same repo-relative path, different keys."""
    world.add("P", NodeKind.PLAN, status=Status.READY)
    world.add(
        "T1", parent="P", target_repo="workers", frontmatter={"declared_files": ["src/app.py"]}
    )
    world.add(
        "T2",
        parent="P",
        target_repo="scheduler",
        frontmatter={"declared_files": ["src/app.py"]},
    )
    snap = world.builder.build()
    assert keys(world.builder.lock_set("P", snap)) == [
        "workers:src/app.py",
        "scheduler:src/app.py",
    ]


def test_a_container_locks_no_file_of_a_descendant_it_no_longer_counts(world: Estate) -> None:
    world.add("P", NodeKind.PLAN, status=Status.READY)
    world.add("T1", parent="P", target_repo="api", frontmatter={"declared_files": ["a.py"]})
    world.add(
        "T2",
        parent="P",
        target_repo="api",
        status=Status.ABANDONED,
        frontmatter={"declared_files": ["b.py"]},
    )
    world.add("Q", NodeKind.PLAN, parent="P", status=Status.DEFERRED)
    world.add("T3", parent="Q", target_repo="api", frontmatter={"declared_files": ["c.py"]})
    assert keys(world.builder.lock_set("P", world.builder.build())) == ["api:a.py"]


@pytest.mark.parametrize(
    ("child_statuses", "started"),
    [
        ([Status.READY, Status.READY], False),
        ([Status.READY, Status.ABANDONED], False),
        ([Status.READY, Status.IMPLEMENTING], True),
        ([Status.COMPLETED, Status.READY], True),
    ],
)
def test_facts_see_a_container_whose_descendant_has_started(
    world: Estate, child_statuses: list[Status], started: bool
) -> None:
    world.add("S", NodeKind.SPEC, status=Status.READY)
    world.add("P", NodeKind.PLAN, parent="S", status=Status.READY)
    for n, status in enumerate(child_statuses):
        claimed_from = Status.READY if status == Status.IMPLEMENTING else None
        world.add(f"T{n}", parent="P", status=status, claimed_from=claimed_from)
    assert world.facts("S").descendant_started is started


def test_a_writer_held_only_by_its_repositorys_migration_chain_shows_blocked_by_task(
    world: Estate,
) -> None:
    migration = {"declared_files": ["core/migrations/versions/001.py"]}
    world.add(
        "A",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        target_repo="core",
        frontmatter=migration,
    )
    world.add("B", target_repo="core", frontmatter=migration)
    world.add("C", target_repo="core")
    assert world.facts("B").unsatisfied_edge is True
    assert world.facts("C").unsatisfied_edge is False


def test_a_writer_held_by_its_migration_chain_names_the_writer_it_waits_behind(
    world: Estate,
) -> None:
    migration = {"declared_files": ["core/migrations/versions/001.py"]}
    world.add(
        "A",
        status=Status.IMPLEMENTING,
        claimed_from=Status.READY,
        target_repo="core",
        frontmatter=migration,
    )
    world.add("B", target_repo="core", frontmatter=migration)
    snap = world.builder.build()
    b = world.nodes.get_node("B")
    assert b is not None
    assert waits_on(snap, b) == (["A"], [])
