"""One dispatch wave's batch: every claimable node with the step it would take next.

Discovery reads and never claims; each chosen node is claimed by `tm task start`, which runs the
same checks again inside its transaction. The wave choice is `engine.selection`'s: pure over the
snapshot this reads once, so a claim and a wave never disagree. Discovery passes its own `Claims`
methods in for a candidate's next action and blocked reason, so a condition still runs its
command exactly as the real claim would.
"""

import json
import logging
import re
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Final

from taskmanager.core.enums import CONTAINERS, NodeKind
from taskmanager.core.lifecycle import LifecycleError
from taskmanager.core.models import Node
from taskmanager.core.status import DecisionEffect, DecisionStatus, Status
from taskmanager.db.utils import lease_alive
from taskmanager.engine import selection
from taskmanager.engine.claims import Claims
from taskmanager.engine.decisions import DecisionOption, read_decision
from taskmanager.engine.decisions.failed import tasks_set_aside
from taskmanager.engine.operations import OperationError
from taskmanager.engine.routing import resolve
from taskmanager.engine.selection.select import tier_caps
from taskmanager.engine.snapshot import (
    cycle_text,
    knot_cycle,
    knot_hash,
    released_waits,
    wait_graph,
    wait_knots,
)
from taskmanager.engine.stepgraph import Snapshot

_log = logging.getLogger(__name__)

# Long enough for a wave to claim what it chose; a run that dies frees its ids by this.
RESERVATION_SECONDS: Final = 600

_KNOT_ID: Final = re.compile(r"decision-wait-cycle-(?P<hash>[0-9a-f]{12})-\d+")


def _model(claims: Claims, snap: Snapshot, node_id: str) -> str | None:
    """The model a reserved node's claim would name, read from `snap` since the node may sit
    outside this run's specs; None once the node has been archived or when its lifecycle cannot
    be read, so one such reservation never stops every session's discovery."""
    node = snap.graph_data().nodes.get(node_id)
    if node is None:
        return None
    try:
        return claims.next_step(node, snap)[1]
    except LifecycleError:
        return None


def _knot_decisions(claims: Claims, h: str) -> list[tuple[int, Node]]:
    """The decisions raised for knot `h`, each with its number, oldest first."""
    prefix = f"decision-wait-cycle-{h}-"
    found = [
        (int(d.id.removeprefix(prefix)), d)
        for d in claims.ops.node_repo.list_nodes(NodeKind.DECISION)
        if d.id.startswith(prefix) and d.id.removeprefix(prefix).isdigit()
    ]
    return sorted(found, key=lambda pair: pair[0])


def _file_waiters(snap: Snapshot, knot: frozenset[str]) -> list[tuple[str, str]]:
    """Each READY task of the knot that waits on a node inside it, with that node, sorted by id."""
    nodes = snap.graph_data().nodes
    waits = wait_graph(snap)
    found = []
    for nid in sorted(knot):
        node = nodes[nid]
        met = min(waits[nid] & knot, default=None)
        if node.status == Status.READY and node.kind not in CONTAINERS and met is not None:
            found.append((nid, met))
    return found


def _proposed(snap: Snapshot, knot: frozenset[str]) -> tuple[str, str] | None:
    """The file waiter of the knot whose deferral sets aside the fewest tasks, then of lowest
    priority, then smallest id, and the node it waits on; None when the knot has no waiter."""
    nodes = snap.graph_data().nodes
    ranked = [
        (len(tasks_set_aside(snap, [nid])), nodes[nid].priority, nid, met)
        for nid, met in _file_waiters(snap, knot)
    ]
    if not ranked:
        return None
    _, _, task, waits_for = min(ranked)
    return task, waits_for


def escalate_wait_knots(claims: Claims, snap: Snapshot) -> list[str]:
    """One open decision per wait cycle that formed, withdrawn once its cycle is gone. A refusal
    is logged and tried again by the next discovery, which must still answer."""
    released = released_waits(snap)
    knots = {knot_hash(k): k for k in wait_knots(snap)}
    raised: list[str] = []
    for h, knot in sorted(knots.items()):
        if released.keys() & knot:
            continue
        try:
            decisions = _knot_decisions(claims, h)
            if any(d.status == DecisionStatus.OPEN for _, d in decisions):
                continue
            if decisions:
                last = decisions[-1][1]
                answer = read_decision(last).answer
                if last.status == DecisionStatus.ANSWERED and not (
                    answer and answer.option == "defer"
                ):
                    continue
            proposal = _proposed(snap, knot)
            if proposal is None:
                continue
            task, waits_for = proposal
            cycle = knot_cycle(snap, task) or []
            lines = [
                f"{nid}; wait cycle {h}: {cycle_text(knot_cycle(snap, nid) or [])}"
                for nid in sorted(knot)
            ]
            for waiter, _ in _file_waiters(snap, knot):
                aside = tasks_set_aside(snap, [waiter])
                lines.append(f"{waiter} sets aside {len(aside)} tasks: {', '.join(aside)}")
            raised.append(
                claims.ops.add_decision(
                    f"{task} is held in a wait cycle: {cycle_text(cycle)}. Defer it?",
                    slug=f"wait-cycle-{h}-{len(decisions) + 1}",
                    context="\n".join(lines),
                    options=[
                        DecisionOption(
                            key="defer",
                            label=f"Defer {task} and what waits on it",
                            description=(
                                "it and every node that waits on it leave their containers' "
                                f"counts; reopen each once {waits_for} lands"
                            ),
                            effect=DecisionEffect.DEFER_WITH_DEPENDENTS,
                        ),
                        DecisionOption(
                            key="wait",
                            label="Keep waiting",
                            description=(
                                "nothing moves until an edge, a deferral or a landing breaks "
                                "the cycle"
                            ),
                        ),
                    ],
                    raised_by=task,
                    blocks=[task],
                    subject=task,
                )
            )
        except OperationError as exc:
            _log.warning("wait cycle %s not escalated: %s", h, exc)
    for decision in claims.ops.node_repo.list_nodes(NodeKind.DECISION):
        match = _KNOT_ID.fullmatch(decision.id)
        if match and decision.status == DecisionStatus.OPEN and match["hash"] not in knots:
            try:
                claims.ops.withdraw_decision(decision.id, "its wait cycle is gone")
            except OperationError as exc:
                _log.warning("wait cycle decision %s not withdrawn: %s", decision.id, exc)
    return raised


def djb2(payload: str) -> int:
    """The `__CHECK h=` checksum `tm wave discover` prints after its payload: a caller that
    echoes the payload back through a model can reject a transcription that is not byte-exact."""
    checksum = 5381
    for byte in payload.encode("utf-8"):
        checksum = (checksum * 33 + byte) & 0xFFFFFFFF
    return checksum


def discover(
    claims: Claims,
    specs: list[str] | None,
    session: str,
    slots: int,
    max_strong: int,
    exclude: list[str] | None = None,
    hold_merge: list[str] | None = None,
    reserve: str | None = None,
    harness: str | None = None,
    reserve_limit: int | None = None,
    only: list[str] | None = None,
    *,
    max_standard: int | None = None,
    max_light: int | None = None,
) -> tuple[str, int]:
    claims.sweep()
    snap = claims.snapshots.build()
    escalate_wait_knots(claims, snap)
    # Before any transaction: the condition runner refuses to run inside one.
    found, held = selection.candidates(
        snap,
        specs,
        repo_order=claims.config.repo_order,
        models=claims.config.models,
        next_step=claims.next_step,
        blocked_reason=claims.blocked_reason,
        gated=selection.gated_repos(claims.config),
        unproved=claims.gate_unproved,
    )
    strong = claims.config.models.strong
    with claims.runtime.db.spec_transaction() if reserve else nullcontext():
        if reserve:
            # A retried discovery of the same run replaces what its lost attempt reserved.
            claims.runtime.unreserve_run(reserve)
        now = datetime.now(tz=UTC)
        leases = claims.runtime.list_leases()
        # The width caps the estate, so every session's leases fill it. A lease parked for an
        # agent (no TTL) is a stopped job nobody runs, so it fills no slot.
        running = [lease for lease in leases if lease.ttl_seconds is not None]
        # `found` predates this transaction, so a claim any session committed since may hold a
        # candidate's node. A hand-over's own lease stays parked until its claim takes it.
        # Each node a live lease holds, and whether that lease is parked.
        leased_now = {
            lease.task_id: lease.ttl_seconds is None
            for lease in leases
            if lease_alive(lease.ttl_seconds, lease.last_heartbeat, now)
        }
        found = [
            c
            for c in found
            if c.node.id not in leased_now or (c.job is not None and leased_now[c.node.id])
        ]
        if only:
            found = [c for c in found if c.node.id in only]
        reserved = claims.runtime.live_reservations(now)
        leased = {lease.task_id for lease in running}
        pending = [_model(claims, snap, node_id) for node_id in reserved if node_id not in leased]
        caps = tier_caps(slots, max_strong, max_standard, max_light)
        free, tier_free = selection.free_width(
            slots, caps, [lease.route for lease in running], pending, strong
        )
        if reserve_limit is not None:
            # Capping the width, not the result, keeps the files of nodes left over out of the
            # wave's file locks, so the next run is offered them.
            free = min(free, reserve_limit)
        # A reserved id takes its files as an excluded one does, but no "excluded by args" line.
        result = selection.select(
            [c for c in found if c.node.id not in reserved],
            snap,
            free,
            tier_free,
            exclude or [],
            hold_merge or [],
            reserved=list(reserved),
            strong=strong,
        )
        if reserve:
            claims.runtime.reserve(
                [str(entry["id"]) for entry in result.chosen],
                session,
                reserve,
                now + timedelta(seconds=RESERVATION_SECONDS),
            )
    harness = harness or claims.config.harness
    chosen = [
        {
            **entry,
            "model": resolve(str(entry["model"]), harness, claims.config),
            "route": entry["model"],
        }
        for entry in result.chosen
    ]
    payload = json.dumps(
        {
            "chosen": chosen,
            "cycles": {knot_hash(k): sorted(k) for k in wait_knots(snap)},
            "held": [*held, *result.held],
            "waiting_for_slot": result.waiting_for_slot,
            "mine": sum(lease.session_id == session for lease in running),
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return payload, len(result.chosen)
