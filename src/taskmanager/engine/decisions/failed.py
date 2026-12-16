from collections.abc import Iterable
from typing import TYPE_CHECKING, cast

from taskmanager.core.enums import CONTAINERS, NodeKind
from taskmanager.core.models import Node
from taskmanager.core.rollup import rollup
from taskmanager.core.status import EXITS, DecisionEffect, DecisionStatus, Status
from taskmanager.engine.decisions.model import DecisionData, DecisionOption, read_decision
from taskmanager.engine.snapshot import stored_status
from taskmanager.engine.stepgraph import Snapshot

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations


def in_play(snap: Snapshot, node_id: str) -> bool:
    """Work that can still run: not a decision, not finished or set aside, and under no node
    that is set aside."""
    node = snap.nodes[node_id]
    if node.kind == NodeKind.DECISION or node.status == Status.DONE or node.status in EXITS:
        return False
    parent = node.parent
    while parent is not None:
        if snap.nodes[parent].status in EXITS:
            return False
        parent = snap.nodes[parent].parent
    return True


def set_aside_closure(snap: Snapshot, roots: Iterable[str]) -> tuple[list[str], set[str]]:
    """`set_aside_with`'s members, and the containers among them that the rollup, not a write,
    moves."""
    members = {r for r in roots if r in snap.nodes and in_play(snap, r)}
    rolled: set[str] = set()
    while True:
        reached = set(members)
        for member in members:
            reached.update(snap.descendants(member))
        added = {
            dependent
            for dependent, dependency in snap.edges
            if dependent not in reached and dependency in reached and in_play(snap, dependent)
        }
        for node_id, node in snap.nodes.items():
            if node_id in members or node_id in added or node.kind not in CONTAINERS:
                continue
            if not in_play(snap, node_id) or not (children := snap.children(node_id)):
                continue
            own = node.status
            statuses = [
                st
                for c in children
                if isinstance(
                    st := Status.DEFERRED if c in members | added else snap.nodes[c].status, Status
                )
            ]
            if isinstance(own, Status) and rollup(own, statuses) in EXITS:
                added.add(node_id)
                rolled.add(node_id)
        if not added:
            return sorted(members), rolled
        members |= added


def set_aside_with(snap: Snapshot, roots: Iterable[str]) -> list[str]:
    """`roots` that are in play and every in-play node that waits on one of them, or on a node
    under one, through an edge of its own, plus each container whose children would all be set
    aside; sorted by id."""
    return set_aside_closure(snap, roots)[0]


_FAILED_OPTION_KEYS = {"abandon", "reopen"}


def last_failed_decision(ops: Operations, node_id: str) -> Node | None:
    """The newest failed decision raised for `node_id`, whatever became of it."""
    raised = [
        d
        for d in ops.node_repo.list_nodes(NodeKind.DECISION)
        if (data := read_decision(d)).raised_by == node_id
        and data.subject == node_id
        and {o.key for o in data.options} == _FAILED_OPTION_KEYS
    ]
    return max(raised, key=lambda d: (d.created_at, d.id), default=None)


def open_failed_decision(ops: Operations, node_id: str, reason: str, evidence: str) -> str:
    return ops.add_decision(
        f"{node_id} failed: abandon, or reopen?",
        context=f"{reason}\n\n{evidence}".strip(),
        options=[
            DecisionOption(
                key="abandon",
                label="Abandon it",
                description="The work is dropped; anything depending on it gets its own ruling.",
                effect=DecisionEffect.ABANDON,
            ),
            DecisionOption(
                key="reopen",
                label=(
                    "Reopen: back to the work, review, landing and failed-step counts cleared, "
                    "the investigation count kept"
                ),
                description="This answer becomes its note.",
                effect=DecisionEffect.REOPEN,
            ),
        ],
        raised_by=node_id,
        blocks=[node_id],
        subject=node_id,
        custom_effect=DecisionEffect.REOPEN,
    )


_STRANDED_KEYS = {"drop_edge", "defer", "abandon"}


def is_stranded(data: DecisionData) -> bool:
    """A decision that asks what becomes of the nodes waiting on its subject."""
    return (
        {o.key for o in data.options} == _STRANDED_KEYS
        and data.raised_by is not None
        and data.raised_by == data.subject
    )


def _under_set_aside(snap: Snapshot, node_id: str) -> bool:
    parent = snap.nodes[node_id].parent
    while parent is not None:
        if snap.nodes[parent].status in EXITS:
            return True
        parent = snap.nodes[parent].parent
    return False


def _dependents_in(snap: Snapshot, node_id: str) -> list[str]:
    subtree = {node_id, *snap.descendants(node_id)}
    found: dict[str, None] = {}
    for dependent, dependency in snap.edges:
        if dependency in subtree and dependent not in subtree and in_play(snap, dependent):
            found[dependent] = None
    return list(found)


def stranded_dependents(ops: Operations, node_id: str) -> list[str]:
    """Nodes outside `node_id`'s subtree whose own edge points at it or at a node under it and
    that still have work ahead of them."""
    return _dependents_in(ops.snapshots.build(), node_id)


def tasks_set_aside(snap: Snapshot, roots: list[str]) -> list[str]:
    """The tasks a set-aside of `roots` takes out with it: the closure's members and what is
    under them, containers left out."""
    members = set_aside_with(snap, roots)
    reached = {*members, *(d for m in members for d in snap.descendants(m) if in_play(snap, d))}
    return sorted(n for n in reached if snap.nodes[n].kind not in CONTAINERS)


def open_stranded_decision(
    ops: Operations,
    node_id: str,
    status: Status,
    dependents: list[str],
    *,
    answered: Node | None = None,
) -> str:
    tasks = tasks_set_aside(ops.snapshots.build(), dependents)
    context = f"Sets aside {len(tasks)} tasks now: {', '.join(tasks)}"
    if answered is not None:
        answer = read_decision(answered).answer
        text = answer.text if answer is not None else ""
        context += f'\n{answered.id} was answered "{text}" with nothing done'
    reach = "each dependent and every node that waits on one"
    return ops.add_decision(
        f"{node_id} was {status}: drop the edge, defer, or abandon the dependents?",
        context=context,
        options=[
            DecisionOption(
                key="drop_edge",
                label="Drop the edge",
                description=f"Each dependent stops waiting on {node_id} and anything under it.",
                effect=DecisionEffect.DROP_EDGE,
            ),
            DecisionOption(
                key="defer",
                label="Defer the dependents",
                description=reach,
                effect=DecisionEffect.DEFER_WITH_DEPENDENTS,
            ),
            DecisionOption(
                key="abandon",
                label="Abandon the dependents",
                description=reach,
                effect=DecisionEffect.ABANDON_WITH_DEPENDENTS,
            ),
        ],
        raised_by=node_id,
        blocks=dependents,
        subject=node_id,
    )


def _open_stranded(ops: Operations) -> list[tuple[str, DecisionData]]:
    return [
        (d.id, data)
        for d in ops.node_repo.list_nodes(NodeKind.DECISION)
        if stored_status(d) == DecisionStatus.OPEN and is_stranded(data := read_decision(d))
    ]


def strand(ops: Operations, node_id: str, status: Status) -> str | None:
    """Opens the decision about the dependents `node_id` leaves behind, unless an ancestor is
    set aside already and holds it. It takes over the open decisions of the nodes under it."""
    snap = ops.snapshots.build()
    if _under_set_aside(snap, node_id) or not (dependents := _dependents_in(snap, node_id)):
        return None
    opened = open_stranded_decision(ops, node_id, status, dependents)
    covered = set(snap.descendants(node_id))
    for decision_id, data in _open_stranded(ops):
        if data.subject in covered:
            ops.withdraw_decision(decision_id, f"covered by {node_id}'s decision")
    return opened


def withdraw_moot_stranded(ops: Operations) -> list[str]:
    """Withdraws each open stranded decision whose subject is gone or is no longer set aside."""
    withdrawn = []
    for decision_id, data in _open_stranded(ops):
        subject = ops.node_repo.get_node(cast(str, data.subject))
        if subject is None:
            reason = f"{data.subject} is gone"
        elif (status := stored_status(subject)) not in (Status.DEFERRED, Status.ABANDONED):
            reason = f"{data.subject} is {status} again"
        else:
            continue
        ops.withdraw_decision(decision_id, reason)
        withdrawn.append(decision_id)
    return withdrawn
