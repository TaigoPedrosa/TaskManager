from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from functools import partial

from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import LifecycleError, claim, fix_round, next_action
from taskmanager.core.lockscope import LockKey, lock_domain
from taskmanager.core.models import Node
from taskmanager.core.status import IN_STEP, Action, JobKind, JobState, Status
from taskmanager.engine.config import ModelsConfig
from taskmanager.engine.routing import model_for
from taskmanager.engine.selection.holds_after import (
    _locked_files,
    blocked_reason,
    repos_of,
    ungated_reason,
)
from taskmanager.engine.selection.holds_before import open_decisions, parked_job_decisions
from taskmanager.engine.snapshot import apply_cycle, cycle_in, with_cycle
from taskmanager.engine.stepgraph import Snapshot

OWNERS_FAILED = "FAILED, the owner's: tm task reopen or abandon"

# Later steps first, so a wave drains work already under way before it starts more.
_STAGE = {
    Action.MERGE: 0,
    Action.SYNC: 0,
    Action.FIX: 1,
    Action.INVESTIGATE: 1,
    Action.REVIEW: 2,
    Action.IMPLEMENT: 3,
}


@dataclass(frozen=True)
class Candidate:
    node: Node
    action: Action
    model: str
    job: str | None
    repos: list[str]


def next_step(
    node: Node, snap: Snapshot, models: ModelsConfig | None = None
) -> tuple[Action | None, str | None]:
    """The action a claim would take now, and the model it would name, from the node's own
    stored cycle and its declared files in `snap`."""
    cycle = cycle_in(snap, node)
    action = next_action(cycle)
    if action is None:
        return None, None
    claimed = claim(cycle)
    return action, model_for(
        action,
        apply_cycle(node, claimed),
        fix_round(claimed),
        models or ModelsConfig(),
        sensitive=cycle.sensitive,
    )


# `candidates` takes a `next_step` parameter of the same name.
_rules_next_step = next_step


def _in_scope(snap: Snapshot, node: Node, specs: list[str] | None) -> bool:
    if specs is None:
        return True
    spec = node.id if node.kind == NodeKind.SPEC else _ancestor_spec(snap, node.id)
    return (spec or "none") in specs


def _ancestor_spec(snap: Snapshot, node_id: str) -> str | None:
    visited: set[str] = set()
    current = node_id
    while True:
        parent = snap.parent(current)
        if parent is None or parent in visited:
            return None
        visited.add(parent)
        if snap.nodes[parent].kind == NodeKind.SPEC:
            return parent
        current = parent


def candidates(
    snap: Snapshot,
    specs: list[str] | None,
    *,
    repo_order: Sequence[str] = (),
    models: ModelsConfig | None = None,
    next_step: Callable[[Node, Snapshot], tuple[Action | None, str | None]] | None = None,
    blocked_reason: Callable[[Node, Snapshot, Action | None], str | None] = blocked_reason,
    gated: Collection[str] | None = None,
    unproved: Callable[[Node, Snapshot], str | None] | None = None,
) -> tuple[list[Candidate], list[str]]:
    """Every claimable node with the step it would take next, later steps first within a
    priority, and the reason each held node cannot be claimed now.

    `next_step` and `blocked_reason` default to this module's own pure rules, over `snap` alone,
    with `models` naming the ids a step runs on;
    `Claims` calls this with its own bound methods instead, so a condition still runs its command
    exactly as a real claim would, and a monkeypatch of `Claims.next_step` still reaches here.
    `repo_order` only orders a `Candidate`'s own `repos`; a `blocked_reason` bound to `Claims`
    carries its own copy for the "nothing to land" check, so a caller passing a custom
    `blocked_reason` must give it the same `repo_order` itself.

    `gated`, when given, names the repositories with a main gate: a node touching any other is
    held now, since its chain could only stop at its landing. `unproved`, when given, is asked
    last for the reason a node's spec has not proved its gate yet.
    """
    models = models or ModelsConfig()
    step = next_step or partial(_rules_next_step, models=models)
    found: list[Candidate] = []
    held: list[str] = []
    data = snap.graph_data()

    def hold(node_id: str, reason: str) -> None:
        held.append(f"{node_id}: {with_cycle(snap, node_id, reason)}")

    for node in data.nodes.values():
        if node.kind == NodeKind.DECISION or not _in_scope(snap, node, specs):
            continue
        waiting = next(
            (j for j in data.jobs.get(node.id, []) if j.state == JobState.NEEDS_AGENT), None
        )
        if waiting is not None:
            lease = data.leases.get(node.id)
            if lease is not None and lease.ttl_seconds is None:
                job_action = Action.MERGE if waiting.kind == JobKind.MERGE else Action.SYNC
                decisions = parked_job_decisions(snap, node.id, waiting)
                if decisions:
                    hold(node.id, f"awaiting decision {', '.join(decisions)}")
                    continue
                found.append(Candidate(node, job_action, models.merge, waiting.id, [waiting.repo]))
            continue
        if Status(node.status) in IN_STEP:
            continue
        try:
            action, model = step(node, snap)
        except LifecycleError as exc:
            # One node the lifecycle cannot read must not stop the wave for every other node.
            hold(node.id, str(exc))
            continue
        if action is None or model is None:
            if node.status == Status.FAILED and not _awaiting_decision(snap, node.id):
                hold(node.id, OWNERS_FAILED)
            continue
        reason = blocked_reason(node, snap, action)
        if reason is not None:
            hold(node.id, reason)
            continue
        repos = repos_of(snap, node.id, repo_order)
        ungated = None if gated is None else ungated_reason(repos, gated)
        if ungated is not None:
            hold(node.id, ungated)
            continue
        gate = None if unproved is None else unproved(node, snap)
        if gate is not None:
            hold(node.id, gate)
            continue
        found.append(Candidate(node, action, model, None, repos))
    return sorted(found, key=lambda c: (_STAGE[c.action], -c.node.priority, c.node.id)), held


def _awaiting_decision(snap: Snapshot, node_id: str) -> bool:
    # A landing block never moves a failed node, so it leaves it to the owner as any other.
    return bool(open_decisions(snap, node_id, None))


def _reserved(
    ids: Sequence[str], snap: Snapshot, *, only_claimable: bool = False
) -> dict[tuple[str, LockKey], str]:
    """Each key the nodes' next claims lock in its domain, with the node that locks it. A node here is one a
    concurrent run of the same tick is about to claim, and that run may be scoped to another spec,
    so each is read from `snap` whether or not it is a candidate here. With `only_claimable`, a
    node that could not be claimed now (held on a dependency, a decision or a lock) locks
    nothing, since it will not run this wave."""
    nodes = snap.graph_data().nodes
    taken: dict[tuple[str, LockKey], str] = {}
    for node_id in ids:
        node = nodes.get(node_id)
        if node is None:
            continue
        try:
            action, _ = next_step(node, snap)
        except LifecycleError:
            # A node the lifecycle cannot read cannot be claimed either, so it locks nothing.
            continue
        if only_claimable and blocked_reason(node, snap, action) is not None:
            continue
        keys = _locked_files(node.id, action, snap)
        domain = lock_domain(snap, node.id, action) if keys and action else ""
        for key in keys:
            taken.setdefault((domain, key), node.id)
    return taken
