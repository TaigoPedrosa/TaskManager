import pytest
from support.leases import take_lease
from test_decision_effects import Kit

from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Job, Lease
from taskmanager.core.status import DecisionEffect, JobKind, JobState, Status
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.decisions.failed import set_aside_with
from taskmanager.engine.operations import OperationError


@pytest.fixture
def kit(estate):
    return Kit(estate)


def _decide(kit: Kit, effect: str, blocks: list[str]) -> str:
    decision_id = kit.ops.add_decision(
        "Set aside?", slug="d1", options=[f"go|Go|why|{effect}"], blocks=blocks
    )
    return decision_id


def _statuses(kit: Kit, *ids: str) -> list[Status]:
    return [kit.node(i).status for i in ids]


def _chain(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("A", parent="P", status=Status.READY)
    kit.add("B", parent="P", status=Status.READY)
    kit.add("C", parent="P", status=Status.READY)
    kit.add("KEEP", parent="P", status=Status.READY)
    kit.depend("B", "A")
    kit.depend("C", "B")


def test_the_closure_holds_each_in_play_node_waiting_on_a_root_transitively(kit: Kit) -> None:
    _chain(kit)
    kit.add("S2", NodeKind.SPEC, status=Status.READY)
    kit.add("Q", NodeKind.PLAN, parent="S2", status=Status.READY)
    kit.add("X", parent="Q", status=Status.READY)
    kit.add("DONE1", parent="Q", status=Status.DONE)
    kit.depend("X", "C")
    kit.depend("DONE1", "A")
    snap = kit.ops.snapshots.build()
    assert set_aside_with(snap, ["A"]) == ["A", "B", "C", "X"]


def test_the_closure_follows_an_edge_to_a_node_under_a_member(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("T", parent="P", status=Status.READY)
    kit.add("SIBLING", parent="P", status=Status.READY)
    kit.add("W", status=Status.READY)
    kit.depend("W", "T")
    snap = kit.ops.snapshots.build()
    assert set_aside_with(snap, ["P"]) == ["P", "W"]
    assert set_aside_with(snap, ["T"]) == ["T", "W"]


def test_the_closure_leaves_a_sibling_wait_inside_a_member_container_alone(kit: Kit) -> None:
    kit.add("ROOT", status=Status.READY)
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("T1", parent="P", status=Status.READY)
    kit.add("T2", parent="P", status=Status.READY)
    kit.depend("P", "ROOT")
    kit.depend("T2", "T1")
    snap = kit.ops.snapshots.build()
    assert set_aside_with(snap, ["ROOT"]) == ["P", "ROOT"]


def test_the_closure_walks_through_neither_a_set_aside_node_nor_what_is_under_one(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.DEFERRED)
    kit.add("UNDER", parent="P", status=Status.READY)
    kit.add("A", status=Status.READY)
    kit.add("GONE", status=Status.ABANDONED)
    kit.add("W", status=Status.READY)
    kit.depend("UNDER", "A")
    kit.depend("W", "GONE")
    snap = kit.ops.snapshots.build()
    assert set_aside_with(snap, ["A", "GONE", "UNDER"]) == ["A"]


def test_a_container_whose_children_are_all_members_joins_with_its_dependent(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("A", parent="P", status=Status.READY)
    kit.add("B", parent="P", status=Status.READY)
    kit.add("W", status=Status.READY)
    kit.depend("W", "P")
    kit.add("ROOT", status=Status.READY)
    kit.depend("A", "ROOT")
    kit.depend("B", "ROOT")
    snap = kit.ops.snapshots.build()
    assert set_aside_with(snap, ["ROOT"]) == ["A", "B", "P", "ROOT", "W"]


def test_an_option_takes_the_two_cascade_effects(kit: Kit) -> None:
    decision_id = kit.ops.add_decision(
        "Q?",
        slug="d1",
        options=["a|A|why|defer_with_dependents", "b|B|why|abandon_with_dependents"],
    )
    effects = [o.effect for o in read_decision(kit.node(decision_id)).options]
    assert effects == [DecisionEffect.DEFER_WITH_DEPENDENTS, DecisionEffect.ABANDON_WITH_DEPENDENTS]


@pytest.mark.parametrize(
    ("effect", "status", "section"),
    [
        ("defer_with_dependents", Status.DEFERRED, "deferral"),
        ("abandon_with_dependents", Status.ABANDONED, "abandonment"),
    ],
)
def test_the_answer_sets_aside_the_blocked_node_and_every_chain_of_dependents(
    kit: Kit, effect: str, status: Status, section: str
) -> None:
    _chain(kit)
    kit.add("S2", NodeKind.SPEC, status=Status.READY)
    kit.add("Q", NodeKind.PLAN, parent="S2", status=Status.READY)
    kit.add("X", parent="Q", status=Status.READY)
    kit.add("QKEEP", parent="Q", status=Status.READY)
    kit.depend("X", "C")
    decision_id = _decide(kit, effect, ["A"])
    kit.ops.answer_decision(decision_id, option="go", text="cut", by="owner")
    assert _statuses(kit, "A", "B", "C", "X", "KEEP", "QKEEP") == [
        status,
        status,
        status,
        status,
        Status.READY,
        Status.READY,
    ]
    assert kit.section("X", section) == f"{decision_id} answered Go: cut"
    answer = kit.ledger.list_events(target_id=decision_id, limit=1)[0]
    assert answer.payload["affected"] == ["A", "B", "C", "X"]
    command = "task defer" if status == Status.DEFERRED else "task abandon"
    for node_id in ("A", "B", "C", "X"):
        event = kit.ledger.list_events(target_id=node_id, limit=1)[0]
        assert event.command == command
        assert event.payload == {"from": "READY", "to": status.value, "decision": decision_id}
    stranded = [
        d
        for d in kit.nodes.list_nodes(NodeKind.DECISION)
        if d.id != decision_id and d.status.value == "OPEN"
    ]
    assert stranded == []


def test_a_plan_whose_open_tasks_are_all_members_rolls_up_and_its_dependent_is_deferred(
    kit: Kit,
) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("A", parent="P", status=Status.READY)
    kit.add("B", parent="P", status=Status.READY)
    kit.depend("B", "A")
    kit.add("W", status=Status.READY)
    kit.depend("W", "P")
    decision_id = _decide(kit, "defer_with_dependents", ["A"])
    kit.ops.answer_decision(decision_id, option="go", by="owner")
    assert _statuses(kit, "A", "B", "P", "W") == [Status.DEFERRED] * 4
    answer = kit.ledger.list_events(target_id=decision_id, limit=1)[0]
    assert answer.payload["affected"] == ["A", "B", "P", "W"]
    assert kit.ledger.list_events(target_id="P", limit=1)[0].command == "rollup"


def test_a_child_of_a_deferred_plan_keeps_its_status(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.DEFERRED)
    kit.add("UNDER", parent="P", status=Status.READY)
    kit.add("A", status=Status.READY)
    kit.depend("UNDER", "A")
    decision_id = _decide(kit, "abandon_with_dependents", ["A"])
    kit.ops.answer_decision(decision_id, option="go", by="owner")
    assert _statuses(kit, "A", "UNDER") == [Status.ABANDONED, Status.READY]


def test_a_member_in_a_step_refuses_the_whole_answer(kit: Kit) -> None:
    _chain(kit)
    kit.add("T", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    kit.depend("T", "A")
    take_lease(
        kit.runtime, Lease(task_id="T", agent_id="a", session_id="s", branch_name="tm/T"), []
    )
    decision_id = _decide(kit, "defer_with_dependents", ["A"])
    before = len(kit.ledger.list_events(limit=1000))
    with pytest.raises(OperationError, match="T") as refused:
        kit.ops.answer_decision(decision_id, option="go", by="owner")
    assert refused.value.status_code == 409
    assert _statuses(kit, "A", "B", "C", "T") == [Status.READY] * 3 + [Status.IMPLEMENTING]
    assert kit.node(decision_id).status.value == "OPEN"
    assert len(kit.ledger.list_events(limit=1000)) == before


def test_a_mid_step_descendant_of_a_member_refuses_the_whole_answer(kit: Kit) -> None:
    kit.add("P", NodeKind.PLAN, status=Status.READY)
    kit.add("T", parent="P", status=Status.IMPLEMENTING, claimed_from=Status.READY)
    kit.add("A", status=Status.READY)
    kit.depend("P", "A")
    take_lease(
        kit.runtime, Lease(task_id="T", agent_id="a", session_id="s", branch_name="tm/T"), []
    )
    decision_id = _decide(kit, "abandon_with_dependents", ["A"])
    with pytest.raises(OperationError, match="T"):
        kit.ops.answer_decision(decision_id, option="go", by="owner")
    assert _statuses(kit, "A", "P", "T") == [Status.READY, Status.READY, Status.IMPLEMENTING]


def test_a_member_whose_landing_is_parked_is_set_aside_with_its_job_ended(kit: Kit) -> None:
    kit.add("A", status=Status.READY)
    kit.add("T", status=Status.MERGING, claimed_from=Status.REVIEWED)
    kit.depend("T", "A")
    take_lease(
        kit.runtime, Lease(task_id="T", agent_id="a", session_id="s", branch_name="tm/T"), []
    )
    kit.jobs.create(
        Job(
            kind=JobKind.MERGE,
            node_id="T",
            repo="api",
            target="main",
            state=JobState.NEEDS_AGENT,
            step="gate",
            worktree="/tmp/parked-T",
            result={"reason": "conflict"},
        )
    )
    kit.runtime.park("T")
    decision_id = _decide(kit, "defer_with_dependents", ["A"])
    kit.ops.answer_decision(decision_id, option="go", by="owner")
    assert _statuses(kit, "A", "T") == [Status.DEFERRED, Status.DEFERRED]
    assert [j.state for j in kit.jobs.for_node("T")] == [JobState.EXPIRED]
    assert kit.runtime.get_lease("T") is None


@pytest.mark.parametrize(
    ("effect", "node_status", "command", "to", "unmoved"),
    [
        ("abandon", Status.READY, "task abandon", Status.ABANDONED, Status.ABANDONED),
        ("defer", Status.READY, "task defer", Status.DEFERRED, Status.DEFERRED),
        ("reopen", Status.FAILED, "task reopen", Status.READY, None),
    ],
)
def test_every_effect_ledgers_each_node_it_moved_and_lists_only_those(
    kit: Kit,
    effect: str,
    node_status: Status,
    command: str,
    to: Status,
    unmoved: Status | None,
) -> None:
    kit.add("T", status=node_status)
    blocks = ["T"]
    if unmoved is not None:
        kit.add("SAME", status=unmoved)
        blocks.append("SAME")
    decision_id = _decide(kit, effect, blocks)
    kit.ops.answer_decision(decision_id, option="go", by="owner")
    row = kit.ledger.list_events(target_id="T", limit=1)[0]
    assert row.command == command
    assert row.payload == {
        "from": node_status.value,
        "to": kit.node("T").status.value,
        "decision": decision_id,
    }
    answer = kit.ledger.list_events(target_id=decision_id, limit=1)[0]
    assert answer.payload["affected"] == ["T"]
    assert kit.ledger.list_events(target_id="SAME", limit=5) == []
    assert kit.node("T").status == to
