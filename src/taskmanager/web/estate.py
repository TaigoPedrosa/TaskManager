"""The estate document: every node, run and decision of the hot and archive stores, each step on
one wave numbering, built in one read for the web to draw every view from.

Waves order steps and mean nothing more. A finished step instance follows its node's previous one
and every dependency's merge; what is still to come is read off `simulate`; a step it never schedules follows the same rule as a finished one, past its last wave.
"""

import hashlib
import heapq
import json
import logging
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from graphlib import TopologicalSorter
from pathlib import Path
from typing import Any, Final, cast

from pydantic import TypeAdapter

from taskmanager.core.enums import CONTAINERS, LedgerCommand, NodeKind, RelationType
from taskmanager.core.lifecycle import Caps, advance, claim, next_action
from taskmanager.core.lockscope import ScopeKey
from taskmanager.core.models import LedgerEvent, Node
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import IN_STEP, Action, ConditionStage, Event, FindingState, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import _COLUMNS as _JOB_COLUMNS
from taskmanager.db.job_repo import _row_to_job
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository, node_keys
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.db.utils import lease_alive, parse_db_datetime
from taskmanager.engine.archive import FINISHED
from taskmanager.engine.chains import meeting, merge_chain
from taskmanager.engine.claims import squash_lines
from taskmanager.engine.config import TIERS, ConfigStore, ProjectConfig, project_name
from taskmanager.engine.decisions import read_decision
from taskmanager.engine.git import tracking
from taskmanager.engine.selection import gated_repos
from taskmanager.engine.simulate import simulate
from taskmanager.engine.snapshot import (
    chain_holder,
    children_holders,
    closes_knot,
    cycle_in,
    release_text,
    released_waits,
    stored_status,
    wait_knots,
    waits_on,
)
from taskmanager.engine.stepgraph import Snapshot
from taskmanager.web.archived import Stores
from taskmanager.web.settings import config_hash
from taskmanager.web.steps import steps_of

_logger = logging.getLogger(__name__)

GIT_TIMEOUT: Final = 10

# A run ending on one of these finished its step; any other ending is retried in the same instance.
_FINISHING: Final = frozenset({Event.COMPLETE, Event.APPROVE, Event.REJECT, Event.MERGED})
_OPEN: Final = ("running", "held")
# The ending a step's best case reaches, as `simulate` assumes it.
_SUCCESS: Final = {
    Action.IMPLEMENT: Event.COMPLETE,
    Action.FIX: Event.COMPLETE,
    Action.INVESTIGATE: Event.COMPLETE,
    Action.REVIEW: Event.APPROVE,
    Action.MERGE: Event.MERGED,
}
_IN_STEP_ACTION: Final = {
    Status.IMPLEMENTING: Action.IMPLEMENT,
    Status.REVIEWING: Action.REVIEW,
    Status.FIXING: Action.FIX,
    Status.INVESTIGATING: Action.INVESTIGATE,
    Status.MERGING: Action.MERGE,
}
# Simulation starts this many waves deep and doubles until it settles.
_FIRST_DEPTH: Final = 8
_FILE_WAITS: Final = frozenset({"overlap", "closes"})
# A bound on the lifecycle walk of one node's remaining steps; a full cycle takes at most six.
_MAX_PLANNED: Final = 12


class EstateError(Exception):
    pass


@contextmanager
def _at(node_id: str) -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        raise EstateError(f"estate build failed at {node_id}: {type(exc).__name__}") from exc


@dataclass
class _Store:
    prefix: str
    snap: Snapshot
    stores: Stores

    @property
    def db(self) -> DatabaseManager:
        return self.stores[1].node_repo.db


@dataclass
class _Instance:
    step: str
    state: str
    runs: list[dict[str, Any]] = field(default_factory=list)
    wave: int = 0
    # The simulated wave `k` that schedules it, 0 when `simulate` does not.
    k: int = 0


def _strand(insts: list[_Instance]) -> None:
    for inst in (i for i in insts if i.state == "planned"):
        inst.state, inst.k = "stuck", 0


def build_estate(hot: Stores, cold: Stores, now: datetime) -> dict[str, Any]:
    root = hot[1].node_repo.db.taskmanager_dir.parent
    project = ConfigStore(root).project()
    stores = [_Store("h", hot[0].snapshot, hot), _Store("a", cold[0].snapshot, cold)]
    home: dict[str, _Store] = {}
    for store in reversed(stores):
        home |= dict.fromkeys(store.snap.graph_data().nodes, store)
    nodes: dict[str, Node] = {i: s.snap.graph_data().nodes[i] for i, s in home.items()}
    work = [i for i, n in nodes.items() if n.kind != NodeKind.DECISION]

    deps, dependents, missing = _depends_on(stores, nodes)
    merge_edges = _merge_edges(stores)
    blocked = {i: _blocked(nodes[i], home[i], missing.get(i, [])) for i in work}
    sections = {k: v for s in reversed(stores) for k, v in _sections(s).items()}
    events = {k: v for s in stores for k, v in _events(s, home).items()}
    last = {k: v for s in stores for k, v in _last_results(s).items()}

    runs: dict[str, list[dict[str, Any]]] = {}
    for node_id in work:
        with _at(node_id):
            runs[node_id] = _runs(node_id, events.get(node_id, []), home[node_id], project, now)

    plans = {i: _plan(home[i].snap, nodes[i]) for i in work}
    simulated = _simulated(hot, project, now, sum(len(p) for p in plans.values()))
    instances = {
        i: _instances(runs[i], nodes[i].status in IN_STEP, plans[i], simulated.get(i, []))
        for i in work
    }
    freed = released_waits(hot[0].snapshot).keys()
    for knot in wait_knots(hot[0].snapshot):
        # A knot whose hold discovery releases is not stuck: its waiter starts and the rest follow.
        if not freed & knot:
            for node_id in knot & instances.keys():
                _strand(instances[node_id])
    hist_max, total, merges = _place(
        instances,
        nodes,
        home,
        deps,
        blocked,
        max((k for ks in simulated.values() for k, _ in ks), default=0),
    )

    git = _GitReads(root, project)
    out_nodes: dict[str, Any] = {}
    for node_id in work:
        out_nodes[node_id] = _node(
            nodes[node_id],
            home[node_id],
            deps,
            dependents,
            blocked[node_id],
            instances[node_id],
            merges.get(node_id),
            _files(nodes[node_id], home, sections, git),
            _failing(nodes[node_id], home[node_id], last),
        )

    decisions = []
    for node_id, node in sorted(
        nodes.items(), key=lambda item: (item[1].created_at, item[0]), reverse=True
    ):
        if node.kind == NodeKind.DECISION:
            with _at(node_id):
                decisions.append(
                    _decision(
                        node, home, dependents, merge_edges, sections, events.get(node_id, [])
                    )
                )

    document: dict[str, Any] = {
        "meta": {
            "estate": project_name(root),
            "now": now.isoformat(),
            "wave": hist_max + 1,
            "total": total,
            "slots": project.dispatch.slots,
            "config": config_hash(root),
            "specs": [
                n.id
                for n in sorted(
                    (nodes[i] for i in work if nodes[i].kind == NodeKind.SPEC),
                    key=lambda n: (stored_status(n) in FINISHED, n.created_at, n.id),
                )
            ],
        },
        "nodes": out_nodes,
        "runs": sorted(
            (r for rs in runs.values() for r in rs),
            key=lambda r: (datetime.fromisoformat(r["start"]), r["id"][0], int(r["id"][1:])),
        ),
        "decisions": decisions,
        "merges": sorted(
            (e for st in stores for e in _merges(st)),
            key=lambda e: (datetime.fromisoformat(e["started_at"]), e["id"]),
        ),
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    document["meta"]["hash"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return document


def _depends_on(
    stores: list[_Store], nodes: Mapping[str, Node]
) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, list[str]]]:
    """Each node's dependencies other than decisions, each node's or decision's dependents, and
    each node's dependencies that name no node: archiving keeps an edge that leaves the archived
    subtree in `external_relations`. A spec whose archive stopped half way holds its edges in both
    stores."""
    edges = [e for s in stores for e in s.snap.graph_data().relations[RelationType.DEPENDS_ON]]
    with stores[1].db.get_state_connection() as conn:
        edges += conn.execute(
            "SELECT source_id, target_id FROM external_relations "
            "WHERE relation_type = ? ORDER BY rowid",
            (RelationType.DEPENDS_ON.value,),
        ).fetchall()
    deps: dict[str, list[str]] = {}
    dependents: dict[str, list[str]] = {}
    missing: dict[str, list[str]] = {}
    for source, target in dict.fromkeys(edges):
        if target not in nodes:
            missing.setdefault(source, []).append(target)
            continue
        if nodes[target].kind != NodeKind.DECISION:
            deps.setdefault(source, []).append(target)
        dependents.setdefault(target, []).append(source)
    return deps, dependents, missing


def _merge_edges(stores: list[_Store]) -> set[tuple[str, str]]:
    """Every `depends_on` pair that holds only its source's merge, in either store."""
    found = {e for s in stores for e in s.snap.graph_data().landing_edges}
    with stores[1].db.get_state_connection() as conn:
        found.update(
            conn.execute(
                "SELECT source_id, target_id FROM external_relations "
                "WHERE relation_type = ? AND stage = ?",
                (RelationType.DEPENDS_ON.value, ConditionStage.MERGE.value),
            ).fetchall()
        )
    return found


def _blocked(node: Node, store: _Store, missing: list[str]) -> list[list[str]]:
    """What `node` waits on as `[id, kind]`, in the order `tm task get` prints `blocked_by`:
    `edge` its own dependency (a missing one first), `inherited` one of a container above it,
    `chain` its repository's migration holder, `children` outside work holding every unfinished
    child of a container, `overlap` a started node in its lock domain holding a conflicting key,
    `closes` a READY task that starting the node would make wait on it, closing a wait cycle,
    `released` the hold discovery lets the node start past to break a wait cycle, with the cycle in
    a third entry."""
    snap = store.snap
    work, _ = waits_on(snap, node)
    closing = closes_knot(snap, node)
    closes = set(closing[0]) if closing else set()
    owners = snap.edge_owners(node.id)
    holder = chain_holder(snap, node)
    held_children = children_holders(snap, node)

    def kind(dep: str) -> str:
        if dep in closes:
            return "closes"
        if dep in owners:
            return "edge" if owners[dep] == node.id else "inherited"
        if dep == holder:
            return "chain"
        return "children" if dep in held_children else "overlap"

    freed = released_waits(snap).get(node.id)
    released = [] if freed is None else [[freed.holder, "released", release_text(freed)]]
    return [[d, "edge"] for d in missing] + [[d, kind(d)] for d in work] + released


def _sections(store: _Store) -> dict[tuple[str, str], str]:
    """The decisions' `context` and the containers' `merge`, the only section text read here."""
    with store.db.get_state_connection() as conn:
        rows = conn.execute(
            "SELECT node_id, section_key, content FROM node_sections "
            "WHERE section_key IN ('context', 'merge')"
        ).fetchall()
    return {(r[0], r[1]): r[2] for r in rows}


def _events(store: _Store, home: Mapping[str, _Store]) -> dict[str, list[LedgerEvent]]:
    return LedgerRepository(store.db).events_of(i for i, s in home.items() if s is store)


# The time spelling a Job's own dump uses, so a landing's rows and phases read alike.
_JSON_TIME: Final = TypeAdapter(datetime)


def _merges(store: _Store) -> list[dict[str, Any]]:
    """One entry per `merge` job that started, with the rows it ran: two queries, however
    many jobs the store holds."""
    with store.db.get_state_connection() as conn:
        jobs = [
            _row_to_job(r)
            for r in conn.execute(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE kind = 'merge' AND started_at IS NOT NULL "
                "ORDER BY rowid"
            ).fetchall()
        ]
        results = conn.execute(
            "SELECT ran_by, node_id, row_key, started_at, seconds, passed, timed_out "
            "FROM verification_results WHERE ran_by IN "
            "(SELECT id FROM jobs WHERE kind = 'merge' AND started_at IS NOT NULL) ORDER BY id"
        ).fetchall()
    verifications = store.snap.graph_data().verifications
    labels = {
        (node_id, v.row_key): f"{v.verification_type.value} {v.target_path}"
        for node_id, rows in verifications.items()
        for v in rows
    }
    rows_of: dict[str, list[dict[str, Any]]] = {}
    for ran_by, node_id, row_key, started, seconds, passed, timed_out in results:
        rows_of.setdefault(ran_by, []).append(
            {
                "node": node_id,
                "row_key": row_key,
                "label": labels.get((node_id, row_key), ""),
                "started_at": None
                if started is None
                else _JSON_TIME.dump_python(parse_db_datetime(started), mode="json"),
                "seconds": seconds,
                "passed": bool(passed),
                "timed_out": bool(timed_out),
            }
        )
    entries = []
    for job in jobs:
        dumped = job.model_dump(mode="json")
        entries.append(
            {
                "id": job.id,
                "node": job.node_id,
                "repo": job.repo,
                "target": job.target,
                "state": job.state.value,
                "started_at": dumped["started_at"],
                "ended_at": dumped["ended_at"],
                "phases": dumped["phases"],
                "rows": rows_of.get(job.id, []),
            }
        )
    return entries


def _last_results(store: _Store) -> dict[tuple[str, str], VerificationRecord]:
    return NodeRepository(store.db).last_verification_results()


def _failing(node: Node, store: _Store, last: Mapping[tuple[str, str], VerificationRecord]) -> int:
    """How many of the node's rows failed on their latest run."""
    rows = store.snap.graph_data().verifications.get(node.id, [])
    return sum(
        1 for v in rows if (r := last.get((node.id, v.row_key))) is not None and not r.passed
    )


def _runs(
    node_id: str,
    events: list[LedgerEvent],
    store: _Store,
    project: ProjectConfig,
    now: datetime,
) -> list[dict[str, Any]]:
    steps = steps_of(events, store.prefix)
    commands = {f"{store.prefix}{e.id}": str(e.command) for e in events}
    lease = store.snap.graph_data().leases.get(node_id)
    rounds: dict[str, int] = {}
    runs = []
    for i, step in enumerate(steps):
        action = step["action"]
        end, end_ev, outcome = step["ended"], step["end_id"], step["outcome"]
        if end is None and i + 1 < len(steps):
            # A new claim took the node over while this one was still open.
            nxt = steps[i + 1]
            end, end_ev, outcome = nxt["started"], nxt["start_id"], "superseded"
        elif end is not None and outcome is None:
            # Ended by a move that is no step event (a reset, a roll-up): the command names it.
            outcome = commands[end_ev]
        elif end is None:
            beat = lease.last_heartbeat if lease else datetime.fromisoformat(step["started"])
            ttl = timedelta(seconds=project.lease_ttl_for(Action(action)))
            outcome = "held" if beat + ttl < now else "running"
        rounds[action] = rounds.get(action, 0) + 1
        route = step["route"]
        runs.append(
            {
                "id": step["start_id"],
                "node": node_id,
                "step": action,
                "round": rounds[action],
                "start": step["started"],
                "end": end,
                "outcome": outcome,
                "agent": step["agent"],
                "model": step["model"],
                "route": route,
                "tier": route if route in TIERS else None,
                "harness": step["harness"],
                "wave": 0,
                "start_ev": step["start_id"],
                "end_ev": end_ev,
            }
        )
    return runs


def _plan(snap: Snapshot, node: Node) -> list[str]:
    """The steps `node` still has to run, the one it is in first, each assumed to succeed."""
    cycle = cycle_in(snap, node)
    if cycle.container and cycle.status == Status.READY:
        # Its implement step is its children's work, which rolls it up to IMPLEMENTED.
        cycle = replace(cycle, status=Status.IMPLEMENTED)
    caps, steps = Caps(), list[str]()
    if cycle.status in IN_STEP:
        current = _IN_STEP_ACTION[cycle.status]
        steps.append(current.value)
        cycle = advance(cycle, _SUCCESS[current], caps)
    while len(steps) < _MAX_PLANNED and (action := next_action(cycle)) is not None:
        steps.append(action.value)
        cycle = advance(claim(cycle), _SUCCESS[action], caps)
    return steps


def _simulated(
    hot: Stores, project: ProjectConfig, now: datetime, open_steps: int
) -> dict[str, list[tuple[int, str]]]:
    """Each node's steps `simulate` schedules past the one in flight, as (k, step), k = 1 now.
    Every wave is `dispatch.slots` wide, at most `dispatch.max_strong`, `dispatch.max_standard` and
    `dispatch.max_light` of it on each tier, and every spec's steps count. The first
    chooses only what every session's running steps and reservations leave free, as
    `tm wave discover` does: each lease with a TTL alive at `now` fills a slot, since the web never
    sweeps a lapsed one, and so does each reserved node; the running steps then settle in it.
    Simulation is bounded by the open steps, but stops short of that once it settles: a wave after
    the first that schedules nothing leaves the snapshot as it was, so every later one is empty
    too."""
    view, repos = hot
    leases = view.snapshot.graph_data().leases.values()
    run = partial(
        simulate,
        view.snapshot,
        size=project.dispatch.slots,
        max_strong=project.dispatch.max_strong,
        max_standard=project.dispatch.max_standard,
        max_light=project.dispatch.max_light,
        specs=None,
        cached_conditions=repos.cache.all_conditions(repos.condition_ttl),
        gated=gated_repos(project),
        models=project.models,
        reserved=list(RuntimeRepository(repos.node_repo.db).live_reservations(now)),
        held=[
            lease.route
            for lease in leases
            if lease.ttl_seconds is not None
            and lease_alive(lease.ttl_seconds, lease.last_heartbeat, now)
        ],
    )
    depth = min(open_steps, _FIRST_DEPTH)
    waves = run(depth=depth)
    while depth < open_steps and waves[-1].entries:
        depth = min(open_steps, depth * 2)
        waves = run(depth=depth)
    found: dict[str, list[tuple[int, str]]] = {}
    for k, wave in enumerate(waves, start=1):
        for entry in wave.entries:
            if not entry.in_flight:
                found.setdefault(entry.id, []).append((k, entry.action.value))
    return found


def _instances(
    runs: list[dict[str, Any]],
    in_step: bool,
    plan: list[str],
    simulated: list[tuple[int, str]],
) -> list[_Instance]:
    """The node's step instances in order: finished, in flight, scheduled, then unscheduled. A
    run that ended without finishing its step joins the instance that retried it."""
    past: list[tuple[int, _Instance]] = []
    waiting: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for i, run in enumerate(runs):
        retried = waiting.pop(run["step"], [])
        if run["outcome"] in _FINISHING or run["outcome"] in _OPEN:
            state = "running" if run["outcome"] in _OPEN else "done"
            past.append((i, _Instance(run["step"], state, [r for _, r in retried] + [run])))
        else:
            waiting[run["step"]] = [*retried, (i, run)]
    if in_step and not any(inst.state == "running" for _, inst in past):
        # In a step whose claim never reached the ledger, whose writes may fail after a commit.
        past.append((len(runs), _Instance(plan[0], "running")))
    if in_step:
        # Its step settles in the first wave, handed to an agent as a waiting job or not.
        simulated = [(k, step) for k, step in simulated if k > 1]
    rest = plan[1:] if in_step else list(plan)
    for _, step in simulated:
        # A sync `simulate` gives a waiting job is no step of the lifecycle's own.
        if step in rest:
            rest.remove(step)
    planned = [_Instance(step, "planned", k=k) for k, step in simulated]
    planned += [_Instance(step, "planned") for step in rest]
    for step, retried in waiting.items():
        target = next((p for p in planned if p.step == step), None)
        if target is not None:
            target.runs[:0] = [r for _, r in retried]
        else:
            # Never retried and never will be: the step ended there.
            past.append((retried[-1][0], _Instance(step, "done", [r for _, r in retried])))
    past.sort(key=lambda item: item[0])
    return [inst for _, inst in past] + planned


def _place(
    instances: dict[str, list[_Instance]],
    nodes: Mapping[str, Node],
    home: Mapping[str, _Store],
    deps: Mapping[str, list[str]],
    blocked: Mapping[str, list[list[str]]],
    last_k: int,
) -> tuple[int, int, dict[str, int | None]]:
    """Every instance's wave, then `meta.wave - 1`, `meta.total` and each container's `merge`."""

    def snap(node_id: str) -> Snapshot:
        return home[node_id].snap

    def tasks_under(node_id: str) -> list[str]:
        if nodes[node_id].kind == NodeKind.TASK:
            return [node_id]
        return [d for d in snap(node_id).descendants(node_id) if nodes[d].kind == NodeKind.TASK]

    waits: dict[str, set[str]] = {n: set() for n in instances}

    def reaches(start: str, goal: str) -> bool:
        seen, todo = set(), [start]
        while todo:
            if (cur := todo.pop()) == goal:
                return True
            if cur not in seen:
                seen.add(cur)
                todo.extend(waits[cur])
        return False

    def wait(node_id: str, on: str) -> None:
        # A wait that would close a cycle orders nothing the other side does not already.
        if on in waits and not reaches(on, node_id):
            waits[node_id].add(on)

    for node_id in instances:
        if nodes[node_id].kind in CONTAINERS:
            for child in snap(node_id).children(node_id):
                wait(node_id, child)
    for node_id in instances:
        # What a container waits on, every node under it waits on too.
        owners = [node_id]
        while (up := snap(owners[-1]).parent(owners[-1])) is not None:
            owners.append(up)
        for dep in (d for owner in owners for d in deps.get(owner, [])):
            for target in tasks_under(dep):
                wait(node_id, target)
        for blocker, kind, *_ in blocked[node_id]:
            # A file wait ends when the code lands on a branch the waiter builds on, which is
            # the landing of the node where the two lines of work meet, not the holder's own.
            wait(
                node_id,
                meeting(snap(node_id), node_id, blocker) if kind in _FILE_WAITS else blocker,
            )

    def has_stuck(node_id: str) -> bool:
        return any(i.state == "stuck" for i in instances[node_id])

    # A node that waits on one with no wave has none either: its holder's merge is not a wave.
    for node_id in TopologicalSorter(waits).static_order():
        if not has_stuck(node_id) and any(has_stuck(d) for d in waits[node_id]):
            _strand(instances[node_id])

    def merged(node_id: str) -> int:
        return max((i.wave for i in instances[node_id] if i.step == Action.MERGE), default=0)

    def after(node_id: str) -> int:
        return 1 + max((merged(d) for d in waits[node_id]), default=0)

    # A dependency is placed before what waits on it. Finished instances first: they never wait
    # on one that is not, and an instance not yet placed reads as wave 0.
    order = list(TopologicalSorter(waits).static_order())
    # In the order the steps ran, so a step lands past every step that had ended when its own
    # run began; a dependency that ran later than its dependent still places first.
    rank = {n: i for i, n in enumerate(order)}
    finished = sorted(
        (
            (datetime.fromisoformat(inst.runs[-1]["start"]), rank[node_id], pos, node_id, inst)
            for node_id in order
            for pos, inst in enumerate(instances[node_id])
            if inst.state == "done"
        ),
        key=lambda item: item[:3],
    )
    ended: list[tuple[datetime, int]] = []
    settled, last = 0, dict.fromkeys(instances, 0)
    for began, _, _, node_id, inst in finished:
        while ended and ended[0][0] < began:
            settled = max(settled, heapq.heappop(ended)[1])
        inst.wave = max(last[node_id] + 1, after(node_id), settled + 1)
        last[node_id] = inst.wave
        heapq.heappush(ended, (datetime.fromisoformat(inst.runs[-1]["end"]), inst.wave))
    hist_max = max((i.wave for insts in instances.values() for i in insts), default=0)
    for node_id in order:
        floor = max(after(node_id), hist_max + last_k + 1)
        wave = 0
        for inst in instances[node_id]:
            if inst.state == "running":
                inst.wave = hist_max + 1
            elif inst.k:
                inst.wave = hist_max + inst.k
            elif inst.state == "planned":
                inst.wave = max(wave + 1, floor)
            wave = inst.wave
            for run in inst.runs:
                run["wave"] = inst.wave
    merges: dict[str, int | None] = {}
    for node_id, node in nodes.items():
        if node.kind in CONTAINERS:
            kids = snap(node_id).children(node_id)
            merged_at = max((merged(c) for c in kids), default=0)
            merges[node_id] = (
                merged_at + 1 if merged_at and not any(has_stuck(c) for c in kids) else None
            )
    total = max([hist_max + 1, *(i.wave for insts in instances.values() for i in insts)])
    return hist_max, total, merges


def _node(
    node: Node,
    store: _Store,
    deps: Mapping[str, list[str]],
    dependents: Mapping[str, list[str]],
    blocked_by: list[list[str]],
    instances: list[_Instance],
    merge: int | None,
    files: list[list[Any]],
    failing: int,
) -> dict[str, Any]:
    snap, data = store.snap, store.snap.graph_data()
    return {
        "id": node.id,
        "kind": node.kind.value,
        "title": node.title,
        "status": stored_status(node).value,
        "state": store.stores[0].display(node),
        "blocked_by": blocked_by,
        "rev": data.revs.get(node.id, 0),
        "created": node.created_at.isoformat(),
        "parent": snap.parent(node.id),
        "children": snap.children(node.id),
        "deps": deps.get(node.id, []),
        "dependents": dependents.get(node.id, []),
        "review": node.review,
        "fix": node.fix,
        "investigations": node.investigations,
        "resume_at": node.resume_at.value if node.resume_at else None,
        "repo": node.target_repo,
        "target": snap.top(node.id),
        "branch": node.branch or f"tm/{node.id}",
        "merge": merge,
        "sched": [[None if i.state == "stuck" else i.wave, i.step, i.state] for i in instances],
        "files": files,
        "findings_open": sum(
            1 for f in data.findings.get(node.id, []) if f.state == FindingState.OPEN
        ),
        "verify_failing": failing,
    }


def _top_of(node_id: str, home: Mapping[str, _Store]) -> str:
    while (up := home[node_id].snap.parent(node_id)) is not None:
        node_id = up
    return node_id


def _decision(
    node: Node,
    home: Mapping[str, _Store],
    dependents: Mapping[str, list[str]],
    merge_edges: set[tuple[str, str]],
    sections: Mapping[tuple[str, str], str],
    events: list[LedgerEvent],
) -> dict[str, Any]:
    data = read_decision(node)
    answer = data.answer
    subject = data.subject or data.raised_by
    holds = dependents.get(node.id, [])
    about = data.subject or (holds[0] if holds else data.raised_by)
    at = answer.answered_at if answer else data.withdrawn_at
    return {
        "id": node.id,
        "slug": node.id.removeprefix("decision-"),
        "question": node.title,
        "context": sections.get((node.id, "context"), ""),
        "state": stored_status(node).value.lower(),
        "options": [[o.key, o.label, o.description, o.recommended] for o in data.options],
        "custom": data.allow_custom,
        "chosen": answer.option if answer else None,
        "text": answer.text if answer else "",
        "rationale": answer.rationale if answer else "",
        "by": (answer.answered_by if answer else data.withdrawn_by) or "",
        "at": at.isoformat() if at else None,
        "raised": node.created_at.isoformat(),
        "withdrawn_reason": data.withdrawn_reason,
        "attachments": node.frontmatter.get("attachments") or [],
        "holds": holds,
        "merge": [h for h in holds if (h, node.id) in merge_edges],
        "subject": subject,
        "spec": _top_of(about, home) if about is not None and about in home else None,
        "previous": _previous_answer(events),
    }


def _previous_answer(events: list[LedgerEvent]) -> dict[str, Any] | None:
    """The answer the decision held before its latest reopen, from the ledger's answer events."""
    ordered = sorted(events, key=lambda e: cast(int, e.id))
    reopen = next(
        (
            i
            for i in range(len(ordered) - 1, -1, -1)
            if ordered[i].command == LedgerCommand.DECISION_REOPEN
        ),
        None,
    )
    if reopen is None:
        return None
    answer = next(
        (e for e in reversed(ordered[:reopen]) if e.command == LedgerCommand.DECISION_ANSWER), None
    )
    if answer is None:
        return None
    said = {"text": "", "rationale": "", "by": answer.actor_id, **answer.diff.get("answer", {})}
    return {
        "chosen": answer.payload["option"],
        "text": said["text"],
        "rationale": said["rationale"],
        "by": said["by"],
        "at": answer.timestamp.isoformat(),
    }


def _files(
    node: Node,
    home: Mapping[str, _Store],
    sections: Mapping[tuple[str, str], str],
    git: _GitReads,
) -> list[list[Any]]:
    """One row per file the node's keys name, `[path, fresh, [[scope, mode], ...]]`: `scope` is
    the `::<symbol>` or `#<heading>` text after the path, empty for the whole file."""
    snap = home[node.id].snap
    scopes: dict[str, list[list[str]]] = {}
    for k in node_keys(node, snap.graph_data().verifications.get(node.id, [])):
        whole = str(ScopeKey(k.key.path, "file", ()))
        scopes.setdefault(k.key.path, []).append([str(k.key)[len(whole) :], k.mode.value])
    repo = node.target_repo
    if not scopes:
        return []
    if repo is None:
        return [[p, False, s] for p, s in scopes.items()]
    if snap.on_target(merge_chain(snap, node.id)[-1]):
        found = _nearest_squash(node.id, repo, home, sections)
        added = git.added(repo, found) if found else frozenset()
        return [[p, added is not None and p in added, s] for p, s in scopes.items()]
    tree = git.tree(repo, snap.top(node.id))
    return [[p, tree is not None and p not in tree, s] for p, s in scopes.items()]


def _nearest_squash(
    node_id: str, repo: str, home: Mapping[str, _Store], sections: Mapping[tuple[str, str], str]
) -> str | None:
    """The commit on the nearest `squash: <repo> <sha>` line: the node's own `:merge`, else its
    plan's, else its spec's. A task's landing writes none, so a task reads its container's."""
    current: str | None = node_id
    while current is not None:
        sha = squash_lines(sections.get((current, "merge"), "")).get(repo)
        if sha:
            return sha
        current = home[current].snap.parent(current)
    return None


@dataclass
class _RepoReads:
    head: str | None
    trees: dict[str, frozenset[str]] = field(default_factory=dict)
    added: dict[str, frozenset[str]] = field(default_factory=dict)


# Per repository directory, what its git said at one HEAD; a build at the same HEAD reads it here.
_READS: dict[Path, _RepoReads] = {}


class _GitReads:
    def __init__(self, root: Path, project: ProjectConfig) -> None:
        self.root = root
        self.project = project
        # One failed read stops this build's reads of the repository, so a hung git costs one
        # timeout, not one per read; the next build tries again.
        self._failed: set[Path] = set()

    def _repo(self, repo: str) -> tuple[Path, _RepoReads]:
        path = (self.root / repo).resolve()
        head = _resolve(path, "HEAD")
        reads = _READS.get(path)
        if reads is None or reads.head != head:
            reads = _READS[path] = _RepoReads(head)
        return path, reads

    def _read(self, path: Path, reads: _RepoReads, *args: str) -> frozenset[str] | None:
        if path in self._failed:
            return None
        try:
            out = subprocess.run(
                ["git", "-C", str(path), *args],
                capture_output=True,
                check=True,
                timeout=GIT_TIMEOUT,
            ).stdout
        except (subprocess.SubprocessError, OSError) as exc:
            self._failed.add(path)
            _logger.warning("git read in %s failed: %s", path, type(exc).__name__)
            return None
        return frozenset(p.decode("utf-8", "surrogateescape") for p in out.split(b"\0") if p)

    def tree(self, repo: str, branch: str) -> frozenset[str] | None:
        path, reads = self._repo(repo)
        remote = self.project.remote(repo)
        ref = f"refs/remotes/{tracking(remote, branch)}" if remote else f"refs/heads/{branch}"
        args = ("ls-tree", "-r", "-z", "--name-only")
        tip = _resolve(path, ref)
        if tip is None:
            # ponytail: a tip its files do not hold (a reftable store) is read by git every build;
            # resolve it through `git rev-parse` once one is in use.
            return self._read(path, reads, *args, ref)
        if tip not in reads.trees and (found := self._read(path, reads, *args, tip)) is not None:
            reads.trees[tip] = found
        return reads.trees.get(tip)

    def added(self, repo: str, sha: str) -> frozenset[str] | None:
        path, reads = self._repo(repo)
        args = (
            "diff-tree",
            "--no-commit-id",
            "-r",
            "-z",
            "--name-only",
            "--diff-filter=A",
        )
        if sha not in reads.added and (found := self._read(path, reads, *args, sha)) is not None:
            reads.added[sha] = found
        return reads.added.get(sha)


def _resolve(repo: Path, ref: str) -> str | None:
    """`ref`'s commit read from the repository's own files, so a cached read needs no git; one
    symbolic step is followed, as from HEAD to its branch."""
    try:
        gitdir = repo / ".git"
        if gitdir.is_file():
            # A worktree or submodule: its HEAD is here, its refs in the common directory.
            gitdir = (repo / gitdir.read_text().removeprefix("gitdir:").strip()).resolve()
        common = gitdir / "commondir"
        commondir = (gitdir / common.read_text().strip()).resolve() if common.is_file() else gitdir
        value = _ref_value(gitdir if ref == "HEAD" else commondir, commondir, ref)
        if value is not None and value.startswith("ref: "):
            value = _ref_value(commondir, commondir, value.removeprefix("ref: "))
    except OSError:
        # No `packed-refs` to fall back on, or a ref file git replaced under the read.
        return None
    return value


def _ref_value(directory: Path, commondir: Path, ref: str) -> str | None:
    loose = directory / ref
    if loose.is_file():
        return loose.read_text().strip()
    packed = (commondir / "packed-refs").read_text()
    return next(
        (line.split(" ", 1)[0] for line in packed.splitlines() if line.endswith(f" {ref}")),
        None,
    )
