"""Every ledger row as an event view, and a window of them merged from the hot and archive stores.

Ledger ids collide across stores, since archiving renumbers the rows it moves, so every id an event
view exposes is namespaced (`h<id>` for audit.db, `a<id>` for archive.db) and a merged stream sorts
by `(timestamp, store, id)`."""

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, cast

from taskmanager.core.enums import LedgerCommand, NodeKind, RelationType
from taskmanager.core.models import LedgerEvent
from taskmanager.core.status import Event
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.schema import OWED_MOVE_COMMAND
from taskmanager.engine.decisions import read_decision
from taskmanager.web.archived import Stores
from taskmanager.web.steps import steps_of

MAX_EVENTS: Final = 5000


class EventType(StrEnum):
    STEPS = "steps"
    MERGES = "merges"
    DECISIONS = "decisions"
    FINDINGS = "findings"
    CHECKS = "checks"
    NOTES = "notes"
    EDITS = "edits"


class IconState(StrEnum):
    """The states the client draws an icon for."""

    IMPLEMENT = "implement"
    REVIEW = "review"
    FIX = "fix"
    MERGE = "merge"
    RUNNING = "running"
    DONE = "done"
    READY = "ready"
    BLOCKED = "blocked"
    HELD = "held"
    WAITING = "waiting"
    FAILED = "failed"
    FINDINGS = "findings"
    WITHDRAWN = "withdrawn"
    ABANDONED = "abandoned"
    SUPERSEDED = "superseded"
    DEFERRED = "deferred"
    NOTE = "note"
    EDIT = "edit"


@dataclass(frozen=True)
class Row:
    store: str  # "h" for audit.db, "a" for archive.db
    event: LedgerEvent

    @property
    def id(self) -> str:
        return f"{self.store}{self.event.id}"


@dataclass(frozen=True)
class NodeRecords:
    """What a node's ledger rows name only by number, and the steps its rows fall inside."""

    findings: Mapping[int, str] = field(default_factory=dict)
    notes: Mapping[int, str] = field(default_factory=dict)
    steps: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True)
class Window:
    """A null `to` is live: everything from `from_` on."""

    from_: datetime | None = None
    to: datetime | None = None
    node: str | None = None
    subtree: bool = False
    types: frozenset[EventType] = frozenset()
    specs: frozenset[str] = frozenset()


@dataclass(frozen=True)
class EventSource:
    """Both stores' ledger rows in `(timestamp, store, id)` order, each node's records, and where
    each node sits: its parent and its top spec, read from whichever store holds it."""

    rows: Sequence[Row]
    records: Mapping[str, NodeRecords]
    parents: Mapping[str, str]
    spec_of: Mapping[str, str]


@dataclass(frozen=True)
class _Ctx:
    p: Mapping[str, Any]
    target: str | None
    records: NodeRecords
    step: Mapping[str, Any] | None

    @property
    def action(self) -> str:
        # A ledger write can be lost (`LedgerRepository._write`), the start of a step among them.
        return str((self.step or {}).get("action", "step"))

    @property
    def section(self) -> str:
        return str(self.target).partition(":")[2]


type Reading = tuple[IconState, str, list[str]]
type Wording = Callable[[_Ctx], Reading]


def _static(state: IconState, title: str) -> Wording:
    return lambda _: (state, title, [])


def _started(c: _Ctx) -> Reading:
    action = c.p["action"]
    state = IconState(action) if action in IconState else IconState.RUNNING
    steps = list(c.records.steps)
    rounds = (
        sum(1 for s in steps[: steps.index(c.step) + 1] if s["action"] == action) if c.step else 1
    )
    title = f"{action.capitalize()} started" + (f", round {rounds}" if rounds > 1 else "")
    model = c.p.get("model")
    lines = [f"Claimed by `{c.p['agent']}`" + (f" on {model}." if model else ".")]
    lines += [
        f"Started past {r['holder']}'s hold to break wait cycle {' -> '.join(r['cycle'])}."
        for r in c.p.get("released_holds", [])
    ]
    return state, title, lines


def _reviewed(c: _Ctx) -> Reading:
    if c.p["event"] == Event.APPROVE:
        return IconState.DONE, "Review approved", []
    raised = [i["number"] for i in (c.step["items"] if c.step else []) if i["kind"] == "raised"]
    return IconState.FINDINGS, "Review rejected", [c.records.findings[n] for n in raised]


def _released(c: _Ctx) -> Reading:
    if c.p["event"] == Event.RELEASE_BLOCKED:
        return IconState.BLOCKED, "Released, blocked", []
    return IconState.READY, "Released", []


def _merged(c: _Ctx) -> Reading:
    event = c.p["event"]
    if event == Event.MERGED:
        return IconState.DONE, "Merged", []
    if event == Event.OWN_DEFECT:
        return IconState.FAILED, "Merge failed on its own defect", []
    if event == Event.RELEASE_BLOCKED:
        return IconState.HELD, "Merge held, release blocked", []
    return IconState.HELD, f"Merge {event}", []


def _stopped_again(c: _Ctx) -> Reading:
    if "to" in c.p:
        return IconState.FAILED, "Merge stopped again, released", []
    return IconState.HELD, f"Merge stopped again, {c.p['step_failures']} step failures", []


_SYNC_KINDS: Final = {
    "own-target": "Own target",
    "own-branch": "Own base",
    "dependency": "Dependency",
}


def _synced(c: _Ctx) -> Reading:
    # A sync recorded before its units were stored names none.
    lines = [
        f"{_SYNC_KINDS[u['kind']]}: `{u['source']}` into `{u['branch']}` in {u['repo']}"
        + (f", resolved by an agent in `{u['resolved'][:12]}`." if "resolved" in u else ".")
        for u in c.p.get("units", [])
    ]
    if c.p.get("review") == "owed":
        return IconState.WAITING, "Branch synced, its resolution owes a review", lines
    return IconState.DONE, "Branch synced", lines


def _rolled_up(c: _Ctx) -> Reading:
    to = c.p["to"]
    state = {"ABANDONED": IconState.ABANDONED, "DEFERRED": IconState.DEFERRED}.get(to)
    if state is None:
        done = to in ("IMPLEMENTED", "DONE", "LANDED")
        state = IconState.DONE if done else IconState.READY
    return state, f"Rolled up to {to}", []


def _changed(add_key: str, remove_key: str, title: str) -> Wording:
    def wording(c: _Ctx) -> Reading:
        lines = [f"+ `{d}`" for d in c.p[add_key]]
        return IconState.EDIT, title, lines + [f"− `{d}`" for d in c.p[remove_key]]

    return wording


def _verified(c: _Ctx) -> Reading:
    detail = f"{c.p['count']} checks"
    # An event that holds neither key reads as the count alone.
    if "cached" in c.p:
        detail += f", {c.p['cached']} cached"
    if "shared" in c.p:
        detail += f", {c.p['shared']} shared"
    if "seconds" in c.p:
        detail += f", {c.p['seconds']} s"
    if c.p["passed"]:
        return IconState.DONE, "Verification passed", [f"{detail}."]
    return IconState.FAILED, "Verification failed", [f"{detail}."]


def _finding(verb: str, state: IconState) -> Wording:
    def wording(c: _Ctx) -> Reading:
        answer = c.p.get("answer")
        return state, f"Finding {c.p['number']} {verb}", [answer] if answer else []

    return wording


def _ruled(c: _Ctx) -> Reading:
    """The owner's ruling on a finding, or its lifting when the decision is reopened."""
    number, ruling, decision = c.p["number"], c.p["ruling"], c.p["decision"]
    if ruling is None:
        return IconState.WAITING, f"Finding {number} no longer ruled", [f"{decision} reopened"]
    state = IconState.DONE if ruling == "dismissed" else IconState.FINDINGS
    return state, f"Finding {number} ruled {ruling}", [decision]


# Each command a ledger write records: the type it files under, and how it reads.
WORDING: Final[Mapping[str, tuple[EventType, Wording]]] = {
    # steps
    "task start": (EventType.STEPS, _started),
    LedgerCommand.TASK_START: (EventType.STEPS, _started),
    "task start undone": (EventType.STEPS, _static(IconState.READY, "Claim undone")),
    "task complete": (
        EventType.STEPS,
        lambda c: (IconState.DONE, f"{c.action.capitalize()} closed", []),
    ),
    "task review": (EventType.STEPS, _reviewed),
    "task release": (EventType.STEPS, _released),
    "lease sweep": (EventType.STEPS, _static(IconState.HELD, "Lease expired")),
    LedgerCommand.LEASE_SWEEP: (EventType.STEPS, _static(IconState.HELD, "Lease expired")),
    LedgerCommand.LEASE_RELEASE: (EventType.STEPS, _static(IconState.READY, "Lease released")),
    LedgerCommand.TASK_HEARTBEAT: (EventType.STEPS, _static(IconState.RUNNING, "Heartbeat")),
    LedgerCommand.TASK_STOP: (EventType.STEPS, _static(IconState.READY, "Stopped")),
    "task reopen": (EventType.STEPS, lambda c: (IconState.READY, f"Reopened to {c.p['to']}", [])),
    "task investigate": (EventType.STEPS, _static(IconState.READY, "Investigation granted")),
    "task reset": (EventType.STEPS, lambda c: (IconState.READY, f"Reset to {c.p['to']}", [])),
    "claim refused": (
        EventType.STEPS,
        lambda c: (IconState.FAILED, "Claim refused", [c.p["error"]]),
    ),
    "task defer": (EventType.STEPS, _static(IconState.DEFERRED, "Deferred")),
    "task abandon": (EventType.STEPS, _static(IconState.ABANDONED, "Abandoned")),
    "rollup": (EventType.STEPS, _rolled_up),
    LedgerCommand.RESTORE: (
        EventType.STEPS,
        lambda c: (IconState.DONE, f"Restored as {c.p['to']}", []),
    ),
    OWED_MOVE_COMMAND: (
        EventType.STEPS,
        lambda c: (
            IconState.DONE,
            f"Upgraded from {c.p['from']} to {c.p['to']}",
            [f"Its {c.p['owed']} is owed."],
        ),
    ),
    # merges
    "job merge": (EventType.MERGES, _merged),
    "job handover": (
        EventType.MERGES,
        lambda c: (IconState.MERGE, "Merge handed over", [f"Taken by `{c.p['agent']}`."]),
    ),
    "job parked": (
        EventType.MERGES,
        lambda c: (IconState.HELD, "Merge parked", [c.p["reason"]]),
    ),
    "job stopped again": (EventType.MERGES, _stopped_again),
    LedgerCommand.GATE_FLAKY: (
        EventType.MERGES,
        lambda c: (
            IconState.NOTE,
            f"Gate flaky: {len(c.p['ids'])} tests passed on rerun",
            [f"`{i}`" for i in c.p["ids"]],
        ),
    ),
    "push on red": (
        EventType.MERGES,
        lambda c: (
            IconState.MERGE,
            f"Pushed on red: {len(c.p['base_failing'])} failures on the target",
            [f"`{i}`" for i in c.p["tip_failing"]],
        ),
    ),
    "job sync": (EventType.MERGES, _synced),
    # decisions
    LedgerCommand.DECISION_ADD: (
        EventType.DECISIONS,
        lambda c: (IconState.WAITING, "Decision raised", [c.p["question"]]),
    ),
    LedgerCommand.DECISION_ANSWER: (
        EventType.DECISIONS,
        lambda c: (
            IconState.DONE,
            f"Decision answered: {c.p['option']}" if c.p["option"] else "Decision answered",
            [],
        ),
    ),
    LedgerCommand.DECISION_REOPEN: (
        EventType.DECISIONS,
        _static(IconState.WAITING, "Decision reopened"),
    ),
    LedgerCommand.DECISION_WITHDRAW: (
        EventType.DECISIONS,
        lambda c: (IconState.WITHDRAWN, "Decision withdrawn", [c.p["reason"]]),
    ),
    LedgerCommand.DECISION_LINK: (
        EventType.DECISIONS,
        _changed("add", "remove", "Decision holds changed"),
    ),
    # findings
    "finding add": (
        EventType.FINDINGS,
        lambda c: (
            IconState.FINDINGS,
            f"Finding {c.p['number']} filed, {c.p['severity']}",
            [c.records.findings[c.p["number"]]],
        ),
    ),
    "finding open": (EventType.FINDINGS, _finding("reopened", IconState.FINDINGS)),
    "finding closed": (EventType.FINDINGS, _finding("closed", IconState.DONE)),
    "finding disputed": (EventType.FINDINGS, _finding("disputed", IconState.FINDINGS)),
    "finding ruled": (EventType.FINDINGS, _ruled),
    # checks
    LedgerCommand.VERIFICATION_RUN: (EventType.CHECKS, _verified),
    "condition met": (
        EventType.CHECKS,
        lambda c: (IconState.DONE, f"Condition {c.p['idx']} met", [c.p["needs"]]),
    ),
    "condition unmet": (
        EventType.CHECKS,
        lambda c: (IconState.WAITING, f"Condition {c.p['idx']} unmet", [c.p["needs"]]),
    ),
    LedgerCommand.ATTACHMENT_CHECK: (
        EventType.CHECKS,
        _static(IconState.DONE, "Attachments checked"),
    ),
    LedgerCommand.PLAN_REVIEW_GATE: (
        EventType.CHECKS,
        _static(IconState.DONE, "Plan review gate"),
    ),
    # notes
    "note add": (
        EventType.NOTES,
        lambda c: (
            IconState.NOTE,
            f"Note {c.p['number']} added",
            [c.records.notes[c.p["number"]]],
        ),
    ),
    # edits
    LedgerCommand.INIT: (EventType.EDITS, _static(IconState.EDIT, "Estate initialized")),
    LedgerCommand.IMPORT: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Imported {c.p['format']}", [f"`{c.p['file']}`"]),
    ),
    LedgerCommand.SPEC_ADD: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, "Spec added", [c.p["title"]]),
    ),
    LedgerCommand.PLAN_ADD: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, "Plan added", [c.p["title"]]),
    ),
    LedgerCommand.TASK_ADD: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, "Task added", [c.p["title"]]),
    ),
    LedgerCommand.TASK_UPDATE: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, "Updated", [f"`{k}`" for k in c.p]),
    ),
    LedgerCommand.TASK_DEPENDS: (
        EventType.EDITS,
        _changed("add", "remove", "Dependencies changed"),
    ),
    LedgerCommand.TASK_MOVE: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Moved from `{c.p['from']}` to `{c.p['to']}`", []),
    ),
    LedgerCommand.PLAN_MOVE: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Moved from `{c.p['from']}` to `{c.p['to']}`", []),
    ),
    "unarchive": (EventType.EDITS, _static(IconState.EDIT, "Unarchived")),
    LedgerCommand.TASK_SUPERSEDE: (
        EventType.EDITS,
        lambda c: (IconState.SUPERSEDED, f"Superseded by `{c.p['superseded_by']}`", []),
    ),
    LedgerCommand.SECTION_SET: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Section {c.section} set", []),
    ),
    LedgerCommand.SECTION_APPEND: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Entry added to section {c.section}", []),
    ),
    LedgerCommand.SECTION_REMOVE: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Section {c.section} removed", []),
    ),
    LedgerCommand.VERIFICATION_ADD: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, "Verification added", [f"{c.p['type']} `{c.p['target']}`"]),
    ),
    "verify remove": (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Verification {c.p['verification_id']} removed", []),
    ),
    "verify replace": (
        EventType.EDITS,
        lambda c: (
            IconState.EDIT,
            f"Verification {c.p['verification_id']} replaced for finding #{c.p['finding']}",
            [f"{c.p['type']} `{c.p['target']}`"],
        ),
    ),
    LedgerCommand.CONDITION_ADD: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Condition {c.p['idx']} added", [c.p["needs"]]),
    ),
    LedgerCommand.CONDITION_REMOVE: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Condition {c.p['idx']} removed", []),
    ),
    LedgerCommand.ATTACH: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Attached `{c.p['asset']}`", []),
    ),
    LedgerCommand.DETACH: (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Detached `{c.p['asset']}`", []),
    ),
    "config set": (EventType.EDITS, lambda c: (IconState.EDIT, f"Config `{c.p['key']}` set", [])),
    "config unset": (
        EventType.EDITS,
        lambda c: (IconState.EDIT, f"Config `{c.p['key']}` unset", []),
    ),
}


def type_of(command: str) -> EventType:
    found = WORDING.get(command)
    return found[0] if found else EventType.EDITS


def _order(row: Row) -> tuple[datetime, str, int]:
    return row.event.timestamp, row.store, cast(int, row.event.id)


def _at_or_before(a: tuple[datetime, str, int], b: tuple[datetime, str, int]) -> bool:
    # Within one store the id is the order things happened; across stores only the time is.
    return a[2] <= b[2] if a[1] == b[1] else a <= b


def _bound(step_id: str, at: str) -> tuple[datetime, str, int]:
    return datetime.fromisoformat(at), step_id[0], int(step_id[1:])


def _run_of(row: Row, steps: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    here = _order(row)
    for step in reversed(steps):
        if not _at_or_before(_bound(step["start_id"], step["started"]), here):
            continue
        if step["end_id"] is None or _at_or_before(here, _bound(step["end_id"], step["ended"])):
            return step
    return None


def _node_of(target: str | None) -> str | None:
    return target.partition(":")[0] if target else None


def event_view(row: Row, records: Mapping[str, NodeRecords]) -> dict[str, Any]:
    e = row.event
    command = str(e.command)
    node = _node_of(e.target_id)
    node = node if node in records else None
    own = records[node] if node is not None else NodeRecords()
    step = _run_of(row, own.steps)
    kind, wording = WORDING.get(command, (EventType.EDITS, _static(IconState.EDIT, command)))
    try:
        state, title, body = wording(_Ctx(e.payload, e.target_id, own, step))
    except KeyError:
        # A row whose payload predates the shape its wording reads reads as its own name.
        state, title, body = IconState.EDIT, command, []
    raw = {
        "id": e.id,
        "timestamp": e.timestamp.isoformat(),
        "actor_id": e.actor_id,
        "command": command,
        "target_id": e.target_id,
        "payload": e.payload,
        "diff": e.diff,
    }
    return {
        "id": row.id,
        "t": e.timestamp.isoformat(),
        "cmd": command,
        "node": node,
        "actor": e.actor_id,
        "type": kind,
        "state": state,
        "title": title,
        "body": body,
        "run": step["start_id"] if step is not None else None,
        "raw": json.dumps(raw, indent=2, ensure_ascii=False),
    }


def _read_store(
    stores: Stores, records: dict[str, NodeRecords], parents: dict[str, str]
) -> list[Row]:
    view, repos = stores
    data = view.snapshot.graph_data()
    # ponytail: reads the store's whole ledger per call; a timestamp index and a ranged query
    # when a ledger outgrows a full read.
    events = LedgerRepository(repos.node_repo.db).after(0)
    by_target: dict[str, list[LedgerEvent]] = {}
    for e in events:
        by_target.setdefault(e.target_id or "", []).append(e)
    for node_id in data.nodes:
        records[node_id] = NodeRecords(
            findings={f.number: f.breaks for f in data.findings.get(node_id, [])},
            notes={n.number: n.text for n in data.notes.get(node_id, [])},
            steps=steps_of(by_target.get(node_id, []), repos.store),
        )
    parents.update({child: parent for parent, child in data.relations[RelationType.CONTAINS]})
    return [Row(repos.store, e) for e in events]


def _specs(hot: Stores, cold: Stores, parents: Mapping[str, str]) -> dict[str, str]:
    """Each node's top spec; a decision's is that of its subject or the node that raised it, else
    of the first node that depends on it, as `estate._decision` reads it."""
    graphs = [hot[0].snapshot.graph_data(), cold[0].snapshot.graph_data()]
    nodes = {k: v for g in reversed(graphs) for k, v in g.nodes.items()}
    holders: dict[str, list[str]] = {}
    for g in graphs:
        for source, target in g.relations[RelationType.DEPENDS_ON]:
            holders.setdefault(target, []).append(source)

    def top(node_id: str) -> str:
        while node_id in parents:
            node_id = parents[node_id]
        return node_id

    spec_of: dict[str, str] = {}
    for node_id, node in nodes.items():
        if node.kind != NodeKind.DECISION:
            spec_of[node_id] = top(node_id)
            continue
        data = read_decision(node)
        held = holders.get(node_id, [])
        about = data.subject or data.raised_by or (held[0] if held else None)
        if about in nodes:
            spec_of[node_id] = top(about)
    return spec_of


def read_events(hot: Stores, cold: Stores) -> EventSource:
    records: dict[str, NodeRecords] = {}
    parents: dict[str, str] = {}
    rows = _read_store(cold, records, parents) + _read_store(hot, records, parents)
    rows.sort(key=_order)
    return EventSource(rows, records, parents, _specs(hot, cold, parents))


def _under(node_id: str | None, root: str, parents: Mapping[str, str]) -> bool:
    while node_id is not None:
        if node_id == root:
            return True
        node_id = parents.get(node_id)
    return False


def in_window(row: Row, window: Window, source: EventSource) -> bool:
    t = row.event.timestamp
    if window.from_ is not None and t < window.from_:
        return False
    if window.to is not None and t > window.to:
        return False
    node = _node_of(row.event.target_id)
    if window.node is not None:
        if window.subtree:
            if not _under(node, window.node, source.parents):
                return False
        elif node != window.node:
            return False
    if window.types and type_of(str(row.event.command)) not in window.types:
        return False
    return not window.specs or source.spec_of.get(node or "") in window.specs


def window_events(window: Window, source: EventSource, *, uncapped: bool = False) -> dict[str, Any]:
    """The window's events newest first, at most `MAX_EVENTS` unless `uncapped`, with `total` the
    count before the cap."""
    rows = [r for r in reversed(source.rows) if in_window(r, window, source)]
    return {
        "events": [event_view(r, source.records) for r in rows[: None if uncapped else MAX_EVENTS]],
        "total": len(rows),
    }


def events_in(
    window: Window, hot: Stores, cold: Stores, *, uncapped: bool = False
) -> dict[str, Any]:
    return window_events(window, read_events(hot, cold), uncapped=uncapped)
