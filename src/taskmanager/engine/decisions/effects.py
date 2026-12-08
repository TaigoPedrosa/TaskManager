from dataclasses import replace
from typing import TYPE_CHECKING

from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.lifecycle import LifecycleError, abandon, defer, reopen
from taskmanager.core.models import Finding
from taskmanager.core.status import (
    EXITS,
    DecisionEffect,
    DecisionStatus,
    FindingState,
    JobState,
    Ruling,
    Severity,
    Status,
)
from taskmanager.engine.decisions.failed import open_stranded_decision, stranded_dependents
from taskmanager.engine.decisions.model import DecisionData, _note, finding_ref, read_decision
from taskmanager.engine.gates import clear_red_targets
from taskmanager.engine.snapshot import apply_cycle, roll_up_ancestors, stored_status

if TYPE_CHECKING:
    from taskmanager.engine.operations import Operations

# A node already where an effect would put it is left as it is, not refused.
_REACHES = {DecisionEffect.ABANDON: Status.ABANDONED, DecisionEffect.DEFER: Status.DEFERRED}

_LIVE_JOBS = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})

# The section each effect appends its note to, beside the ledger entry.
_NOTE_SECTION = {
    DecisionEffect.ABANDON: "abandonment",
    DecisionEffect.DEFER: "deferral",
    DecisionEffect.REOPEN: "reopen",
}


def chosen_effect(data: DecisionData) -> DecisionEffect:
    if data.answer is None:
        return DecisionEffect.NONE
    if data.answer.option is None:
        return data.custom_effect
    return next(o.effect for o in data.options if o.key == data.answer.option)


def _ruled(finding: Finding, ruling: Ruling, decision_id: str) -> Finding:
    """`finding` as `ruling` leaves it: a dismissed finding is closed, a minor one no longer holds
    the landing, and an upheld one is open and blocking whatever answered it."""
    changed: dict[str, object]
    if ruling == Ruling.DISMISSED:
        changed = {"state": FindingState.CLOSED}
    elif ruling == Ruling.MINOR:
        changed = {"severity": Severity.MINOR}
    else:
        changed = {"state": FindingState.OPEN, "severity": Severity.BLOCKING}
    return finding.model_copy(update={**changed, "ruling": ruling, "ruled_by": decision_id})


def _named_finding(ops: Operations, decision_id: str, ref: str) -> Finding:
    # Operations imports this module, so importing it back at load time would be circular.
    from taskmanager.engine.operations import OperationError

    node_id, number = finding_ref(ref)
    found = next((f for f in ops.node_repo.get_findings(node_id) if f.number == number), None)
    if found is None:
        raise OperationError(f"'{decision_id}' rules on {ref}, which is no finding", 409)
    if found.ruled_by is not None:
        raise OperationError(
            f"{ref} is already ruled {found.ruling} by {found.ruled_by}: a finding is ruled "
            "once, so reopen that decision to rule it again",
            409,
        )
    return found


def apply_ruling(
    ops: Operations, decision_id: str, data: DecisionData, option: str | None
) -> list[Finding]:
    """Rule each finding the decision names as the chosen `option` says, inside the caller's
    transaction; a custom answer, which chose no option, or an option with no ruling, rules
    nothing."""
    ruling = next((o.ruling for o in data.options if o.key == option), None)
    if ruling is None:
        return []
    ruled = [
        _ruled(_named_finding(ops, decision_id, ref), ruling, decision_id) for ref in data.findings
    ]
    for finding in ruled:
        ops.node_repo.rule_finding(finding)
    return ruled


def lift_ruling(ops: Operations, decision_id: str, data: DecisionData) -> list[Finding]:
    """The findings `decision_id` ruled, no longer ruled once it is reopened: what the ruling
    changed stays, and the next answer rules again."""
    lifted: list[Finding] = []
    for ref in data.findings:
        node_id, number = finding_ref(ref)
        for f in ops.node_repo.get_findings(node_id):
            if f.number == number and f.ruled_by == decision_id:
                lifted.append(f.model_copy(update={"ruling": None, "ruled_by": None}))
    for finding in lifted:
        ops.node_repo.rule_finding(finding)
    return lifted


def _children_all_completed(ops: Operations, node_id: str) -> bool:
    counted = [
        s
        for c in ops.node_repo.get_children(node_id)
        if (child := ops.node_repo.get_node(c)) is not None
        and (s := stored_status(child)) not in EXITS
    ]
    return bool(counted) and all(s == Status.COMPLETED for s in counted)


def _open_decisions_on(ops: Operations, node_id: str) -> list[str]:
    """The open decisions a reopen waits behind; one holding only the landing leaves the work
    the reopen sends the node back to."""
    landing = set(ops.node_repo.landing_dependencies(node_id))
    return [
        d
        for d in ops.node_repo.get_dependencies(node_id)
        if d not in landing
        and (dep := ops.node_repo.get_node(d)) is not None
        and dep.kind == NodeKind.DECISION
        and stored_status(dep) == DecisionStatus.OPEN
    ]


def _parked(ops: Operations, node_id: str) -> bool:
    """Every live job of `node_id` stopped for an agent and none handed to one: the lease tm
    parked has no ttl, and no process runs in the job."""
    live = [j for j in ops.job_repo.for_node(node_id) if j.state in _LIVE_JOBS]
    lease = ops.runtime_repo.get_lease(node_id)
    return (
        bool(live)
        and all(j.state == JobState.NEEDS_AGENT for j in live)
        and lease is not None
        and lease.ttl_seconds is None
    )


def _set_parked_jobs_aside(ops: Operations, node_id: str) -> None:
    # Claims imports this package, so importing it back at load time would be circular.
    from taskmanager.engine.claims.sweep import expire_jobs

    expire_jobs(ops, ops.job_repo, node_id)
    ops.runtime_repo.release_lease(node_id)


def apply_effect(ops: Operations, decision_id: str, effect: DecisionEffect) -> list[str]:
    """Apply an answered decision's effect to every node it blocks, inside the caller's
    transaction, and return the nodes it changed. A node the effect cannot apply to refuses the
    whole answer, so no node is ever half-ruled."""
    # Operations imports this module, so importing it back at load time would be circular.
    from taskmanager.engine.operations import OperationError, validated_write

    if effect == DecisionEffect.NONE:
        return []
    decision = ops.node_repo.get_node(decision_id)
    if decision is None:
        raise OperationError(f"decision '{decision_id}' not found", 404)
    data = read_decision(decision)
    blocked = ops.node_repo.get_blocked_by(decision_id)
    # A landing parked for the owner is no step running: setting the node aside ends it first.
    parked = [n for n in blocked if effect in _REACHES and _parked(ops, n)]
    for node_id in parked:
        _set_parked_jobs_aside(ops, node_id)
    busy = [n for n in blocked if ops.busy(n)]
    if busy:
        raise OperationError(
            f"'{decision_id}' cannot {effect} {', '.join(busy)} while a step runs: "
            "wait for it to end, or stop it",
            409,
        )
    note = _note(decision_id, data)
    # The effect moves every node the decision blocks, so every write rule judges them.
    with validated_write(ops.node_repo, ops.snapshots, set(blocked)):
        set_aside: dict[str, Status] = {}
        for node_id in blocked:
            if effect == DecisionEffect.DROP_EDGE:
                if data.subject is None:
                    raise OperationError(
                        f"'{decision_id}' names no subject to drop an edge to", 400
                    )
                ops.node_repo.remove_relation(node_id, data.subject, RelationType.DEPENDS_ON)
                continue
            node = ops.node_repo.get_node(node_id)
            if node is None or node.status == _REACHES.get(effect):
                continue
            if effect == DecisionEffect.REOPEN and (waiting := _open_decisions_on(ops, node_id)):
                raise OperationError(
                    f"'{node_id}' cannot reopen while {', '.join(waiting)} is open", 409
                )
            current = ops.snapshots.cycle(node)
            if node_id in parked:
                # The merge its parked job was claimed for ends as a blocked release would,
                # with no failed step counted.
                current = replace(current, status=current.claimed_from or current.status)
            try:
                if effect == DecisionEffect.ABANDON:
                    cycle = abandon(current)
                elif effect == DecisionEffect.DEFER:
                    cycle = defer(current)
                else:
                    cycle = reopen(current, _children_all_completed(ops, node_id))
            except LifecycleError as exc:
                raise OperationError(
                    f"'{decision_id}' cannot {effect} '{node_id}': {exc}", 409
                ) from exc
            updated = apply_cycle(node, cycle)
            if effect == DecisionEffect.REOPEN:
                updated.verdict = None
            ops.node_repo.save_node(updated)
            clear_red_targets(ops.node_repo, node_id)
            ops.append_section(node_id, _NOTE_SECTION[effect], note)
            if cycle.status in (Status.ABANDONED, Status.DEFERRED):
                set_aside[node_id] = cycle.status
            roll_up_ancestors(ops, node_id)
        # Read once every blocked node holds its ruling: a dependent this same effect rules is
        # not stranded, and a decision opened on it would block a node that is already set aside.
        for node_id, status in set_aside.items():
            if dependents := stranded_dependents(ops, node_id):
                open_stranded_decision(ops, node_id, status, dependents)
    return blocked
