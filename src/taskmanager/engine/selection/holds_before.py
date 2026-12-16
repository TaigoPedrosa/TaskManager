from taskmanager.core.models import Job, Node
from taskmanager.core.status import EXITS, Action, DecisionStatus, JobKind, JobState, Status
from taskmanager.db.utils import lease_alive
from taskmanager.engine.chains import satisfied
from taskmanager.engine.stepgraph import Snapshot

_LIVE_JOBS = frozenset({JobState.RUNNING, JobState.NEEDS_AGENT})
# A command job runs under its step's lease, which holds the node itself.
_HOLDING_KINDS = frozenset({JobKind.MERGE, JobKind.SYNC})


def _set_aside_ancestor(snap: Snapshot, node_id: str) -> str | None:
    """The nearest ancestor in an exit status: setting a spec or plan aside sets aside its whole
    subtree without rewriting any descendant's own status, so reopening it restores them all."""
    visited: set[str] = set()
    parent = snap.parent(node_id)
    while parent is not None and parent not in visited:
        if snap.status(parent) in EXITS:
            return parent
        visited.add(parent)
        parent = snap.parent(parent)
    return None


def open_decisions(snap: Snapshot, node_id: str, action: Action | None) -> list[str]:
    """The open decisions holding `node_id`'s `action`: its own landing edges hold only a merge."""
    edges = snap.inherited_edges(node_id, landing=action == Action.MERGE)
    return [d for d in edges if snap.status(d) == DecisionStatus.OPEN]


def stop_slug(job_id: str, n: int) -> str:
    return f"stop-{job_id}-{n}"


def parked_job_decisions(snap: Snapshot, node_id: str, job: Job) -> list[str]:
    """The open decisions a parked job waits behind before it is handed to an agent: whatever
    holds a landing's merge step, and for a sync only the decisions its own stop raised on the
    node's landing, since any other block on the landing leaves a sync to run."""
    if job.kind == JobKind.MERGE:
        return open_decisions(snap, node_id, Action.MERGE)
    prefix = f"decision-{stop_slug(job.id, 0)[:-1]}"
    return [
        d
        for d in snap.inherited_edges(node_id)
        if d.startswith(prefix)
        and snap.landing_edge(node_id, d)
        and snap.status(d) == DecisionStatus.OPEN
    ]


def blocked_reason_before_condition(
    node: Node, snap: Snapshot, action: Action | None = None
) -> str | None:
    """The claimability checks a condition's command must never wait behind: a live landing or
    sync job, a held lease, an open decision holding `action`, an unsatisfied edge or a set-aside
    ancestor. None when none of these blocks `node`."""
    aside = _set_aside_ancestor(snap, node.id)
    if aside is not None:
        return f"under {aside} ({snap.status(aside)})"
    data = snap.graph_data()
    live = [
        j for j in data.jobs.get(node.id, []) if j.state in _LIVE_JOBS and j.kind in _HOLDING_KINDS
    ]
    if live:
        job = live[0]
        if job.kind == JobKind.SYNC:
            return f"syncing {job.target}"
        return f"landing job {job.id} is {job.state}"
    lease = data.leases.get(node.id)
    if lease is not None and lease_alive(lease.ttl_seconds, lease.last_heartbeat, data.built_at):
        return f"held by {lease.agent_id}"
    decisions = open_decisions(snap, node.id, action)
    if decisions:
        return f"awaiting decision {', '.join(decisions)}"
    edges = snap.inherited_edges(node.id)
    waiting = [
        d for d in edges if isinstance(snap.status(d), Status) and not satisfied(snap, node.id, d)
    ]
    if waiting:
        return f"waits on {', '.join(waiting)}"
    return None
