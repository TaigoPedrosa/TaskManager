import ast
import collections
import gc
import json
import shutil
from collections.abc import Generator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support.seeds import checkpoint

import taskmanager
from taskmanager.core.enums import LedgerCommand, NodeKind, RelationType
from taskmanager.core.models import Finding, LedgerEvent, Node, NodeRelation, Note
from taskmanager.core.status import FindingState, Severity, Status
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import UNARCHIVE_COMMAND, archive_spec
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.archived import Stores, archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos
from taskmanager.web.events import (
    MAX_EVENTS,
    WORDING,
    EventType,
    IconState,
    NodeRecords,
    Row,
    Window,
    event_view,
    events_in,
)
from taskmanager.web.steps import steps_of

SRC = Path(taskmanager.__file__).parent
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)

# Each function a ledger command passes through on its way to a row. A call counts where the file
# defines that function with a `command` parameter; the parameter's position comes from there.
_WRITERS = {"_ledger", "_record_ledger", "_advance", "_rewrite", "_set_aside", "_move", "record"}
# The callback a config operation is handed: it is a parameter there, so no module defines it
# for the call to find, and its command is always the first argument.
_CALLBACK_FILE = Path("engine") / "operations" / "config.py"
# A LedgerEvent built from a stored row is a read, not a write.
_READERS = {"_row_to_event"}
# Commands built at run time, as the source spells them, with every value each can take.
_BUILT = {
    "'finding ' + state.value": {f"finding {s}" for s in FindingState},
    "UNARCHIVE_COMMAND": {UNARCHIVE_COMMAND},
    "_LEDGER_COMMAND[effect]": {
        "task abandon",
        "task defer",
        "task reopen",
        "task investigate",
    },
}


def _calls(node: ast.AST, fn: str | None) -> Iterator[tuple[ast.Call, str | None]]:
    for child in ast.iter_child_nodes(node):
        inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
        if isinstance(child, ast.Call):
            yield child, fn
        yield from _calls(child, inner)


def _name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return call.func.id if isinstance(call.func, ast.Name) else None


def _resolve(expr: ast.expr, fn: str | None, where: str, unread: list[str]) -> set[str]:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return _resolve(expr.body, fn, where, unread) | _resolve(expr.orelse, fn, where, unread)
    member = expr.value if isinstance(expr, ast.Attribute) and expr.attr == "value" else expr
    if (
        isinstance(member, ast.Attribute)
        and isinstance(member.value, ast.Name)
        and member.value.id == "LedgerCommand"
    ):
        return {LedgerCommand[member.attr].value}
    # A writer handing on the command it was given: its own callers are collected.
    if isinstance(expr, ast.Name) and expr.id == "command" and fn in _WRITERS:
        return set()
    if ast.unparse(expr) in _BUILT:
        return _BUILT[ast.unparse(expr)]
    unread.append(f"{where} {ast.unparse(expr)}")
    return set()


def _positions(tree: ast.Module) -> dict[str, int]:
    """Where each writer this file defines takes its command, counted from the first argument a
    call passes; a writer is called from modules other than the one that defines it."""
    found = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in _WRITERS:
            names = [a.arg for a in fn.args.args if a.arg != "self"]
            if "command" in names:
                found[fn.name] = names.index("command")
    return found


def _visible_positions(
    path: Path, tree: ast.Module, defined: dict[Path, dict[str, int]]
) -> dict[str, int]:
    """The writers a file can call: its own (a function of the same name with no command parameter hides the others), else its package's, else a name only one module
    defines; the same name in two modules takes a different signature in each."""
    owners = collections.Counter(name for found in defined.values() for name in found)
    visible = {
        name: position
        for found in defined.values()
        for name, position in found.items()
        if owners[name] == 1
    }
    for found in (d for p, d in defined.items() if p.parent == path.parent and p != path):
        visible |= found
    own = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name in _WRITERS}
    return {name: p for name, p in visible.items() if name not in own} | defined[path]


def _written_commands() -> tuple[set[str], list[str]]:
    found = {c.value for c in LedgerCommand}
    unread: list[str] = []
    trees = {path: ast.parse(path.read_text()) for path in sorted(SRC.rglob("*.py"))}
    defined = {path: _positions(tree) for path, tree in trees.items()}
    for path, tree in trees.items():
        positions = _visible_positions(path, tree, defined)
        if path.relative_to(SRC) == _CALLBACK_FILE:
            positions = positions | {"record": 0}
        for call, fn in _calls(tree, None):
            name = _name(call)
            if fn in _READERS or (name != "LedgerEvent" and name not in positions):
                continue
            given = next((k.value for k in call.keywords if k.arg == "command"), None)
            position = positions.get(name or "")
            if given is None and position is not None and len(call.args) > position:
                given = call.args[position]
            if given is not None:
                where = f"{path.relative_to(SRC)}:{call.lineno}"
                found |= _resolve(given, fn, where, unread)
    return found, unread


def test_the_wording_table_covers_every_command_a_ledger_write_records() -> None:
    written, unread = _written_commands()

    assert unread == []
    for command in (
        "task start undone",
        "condition met",
        "job parked",
        "job stopped again",
        "job sync",
        "finding open",
        "task defer",
        "config set",
    ):
        assert command in written
    assert sorted(written - set(WORDING)) == []


def _row(
    command: str,
    target: str | None = "T1",
    payload: dict[str, Any] | None = None,
    *,
    id: int = 1,
    store: str = "h",
    at: datetime = T0,
) -> Row:
    return Row(
        store,
        LedgerEvent(
            id=id,
            timestamp=at,
            actor_id="agent-1",
            command=command,
            target_id=target,
            payload=payload or {},
        ),
    )


def _view(row: Row, records: NodeRecords | None = None) -> dict[str, Any]:
    return event_view(row, {"T1": records or NodeRecords()})


def test_a_command_the_table_lacks_reads_as_its_own_name() -> None:
    view = _view(_row("brand new thing"))

    assert (view["type"], view["state"], view["title"], view["body"]) == (
        EventType.EDITS,
        IconState.EDIT,
        "brand new thing",
        [],
    )


# One reading per table entry and per payload that reads differently, each read over a node whose
# finding 2 and note 3 hold text, at a `<node>:objective` target.
_READINGS: list[tuple[str, dict[str, Any], EventType, IconState, str, list[str]]] = [
    (
        "task start",
        {"action": "review", "agent": "r1", "model": "opus"},
        EventType.STEPS,
        IconState.REVIEW,
        "Review started",
        ["Claimed by `r1` on opus."],
    ),
    (
        "task start",
        {"action": "sync", "agent": "s1"},
        EventType.STEPS,
        IconState.RUNNING,
        "Sync started",
        ["Claimed by `s1`."],
    ),
    (
        "task_start",
        {"action": "fix", "agent": "f1"},
        EventType.STEPS,
        IconState.FIX,
        "Fix started",
        ["Claimed by `f1`."],
    ),
    ("task start undone", {}, EventType.STEPS, IconState.READY, "Claim undone", []),
    (
        "task complete",
        {"event": "complete", "to": "IMPLEMENTED"},
        EventType.STEPS,
        IconState.DONE,
        "Step closed",
        [],
    ),
    (
        "task review",
        {"event": "approve", "to": "REVIEWED"},
        EventType.STEPS,
        IconState.DONE,
        "Review approved",
        [],
    ),
    (
        "task review",
        {"event": "reject", "to": "REVIEWED"},
        EventType.STEPS,
        IconState.FINDINGS,
        "Review rejected",
        [],
    ),
    (
        "task release",
        {"event": "release", "to": "READY"},
        EventType.STEPS,
        IconState.READY,
        "Released",
        [],
    ),
    (
        "task release",
        {"event": "release_blocked", "to": "READY"},
        EventType.STEPS,
        IconState.BLOCKED,
        "Released, blocked",
        [],
    ),
    (
        "lease sweep",
        {"event": "expired", "to": "READY"},
        EventType.STEPS,
        IconState.HELD,
        "Lease expired",
        [],
    ),
    ("lease_sweep", {}, EventType.STEPS, IconState.HELD, "Lease expired", []),
    ("lease_release", {}, EventType.STEPS, IconState.READY, "Lease released", []),
    ("task_heartbeat", {}, EventType.STEPS, IconState.RUNNING, "Heartbeat", []),
    ("task_stop", {}, EventType.STEPS, IconState.READY, "Stopped", []),
    ("task reopen", {"to": "READY"}, EventType.STEPS, IconState.READY, "Reopened to READY", []),
    (
        "task investigate",
        {"to": "FAILED"},
        EventType.STEPS,
        IconState.READY,
        "Investigation granted",
        [],
    ),
    (
        "task reset",
        {"to": "IMPLEMENTED"},
        EventType.STEPS,
        IconState.READY,
        "Reset to IMPLEMENTED",
        [],
    ),
    ("task defer", {"to": "DEFERRED"}, EventType.STEPS, IconState.DEFERRED, "Deferred", []),
    ("task abandon", {"to": "ABANDONED"}, EventType.STEPS, IconState.ABANDONED, "Abandoned", []),
    (
        "rollup",
        {"to": "IMPLEMENTED"},
        EventType.STEPS,
        IconState.DONE,
        "Rolled up to IMPLEMENTED",
        [],
    ),
    ("rollup", {"to": "DONE"}, EventType.STEPS, IconState.DONE, "Rolled up to DONE", []),
    ("rollup", {"to": "DONE"}, EventType.STEPS, IconState.DONE, "Rolled up to DONE", []),
    ("rollup", {"to": "LANDED"}, EventType.STEPS, IconState.DONE, "Rolled up to LANDED", []),
    (
        "rollup",
        {"to": "IMPLEMENTING"},
        EventType.STEPS,
        IconState.READY,
        "Rolled up to IMPLEMENTING",
        [],
    ),
    ("restore", {"to": "DONE"}, EventType.STEPS, IconState.DONE, "Restored as DONE", []),
    (
        "db migrate",
        {"from": "LANDED", "to": "DONE", "owed": "review"},
        EventType.STEPS,
        IconState.DONE,
        "Upgraded from LANDED to DONE",
        ["Its review is owed."],
    ),
    ("job merge", {"event": "merged"}, EventType.MERGES, IconState.DONE, "Merged", []),
    (
        "job merge",
        {"event": "own_defect"},
        EventType.MERGES,
        IconState.FAILED,
        "Merge failed on its own defect",
        [],
    ),
    (
        "job merge",
        {"event": "release_blocked"},
        EventType.MERGES,
        IconState.HELD,
        "Merge held, release blocked",
        [],
    ),
    ("job merge", {"event": "expired"}, EventType.MERGES, IconState.HELD, "Merge expired", []),
    (
        "job handover",
        {"job": 3, "agent": "m1"},
        EventType.MERGES,
        IconState.MERGE,
        "Merge handed over",
        ["Taken by `m1`."],
    ),
    (
        "job parked",
        {"job": 3, "reason": "gate red"},
        EventType.MERGES,
        IconState.HELD,
        "Merge parked",
        ["gate red"],
    ),
    (
        "gate flaky",
        {"job": 3, "repo": "api", "ids": ["tests/test_a.py::test_x", "GATE mypy"]},
        EventType.MERGES,
        IconState.NOTE,
        "Gate flaky: 2 tests passed on rerun",
        ["`tests/test_a.py::test_x`", "`GATE mypy`"],
    ),
    (
        "job stopped again",
        {"step_failures": 2},
        EventType.MERGES,
        IconState.HELD,
        "Merge stopped again, 2 step failures",
        [],
    ),
    (
        "job stopped again",
        {"event": "release", "to": "FAILED"},
        EventType.MERGES,
        IconState.FAILED,
        "Merge stopped again, released",
        [],
    ),
    (
        "push on red",
        {"job": 3, "tip_failing": ["t::a"], "base_failing": ["t::a", "t::b"], "agent": "wf"},
        EventType.MERGES,
        IconState.MERGE,
        "Pushed on red: 2 failures on the target",
        ["`t::a`"],
    ),
    (
        "claim refused",
        {"error": "no lease", "from": "READY", "to": "READY", "step_failures": 1},
        EventType.STEPS,
        IconState.FAILED,
        "Claim refused",
        ["no lease"],
    ),
    ("job sync", {"state": "succeeded"}, EventType.MERGES, IconState.DONE, "Branch synced", []),
    (
        "job sync",
        {
            "state": "succeeded",
            "units": [
                {"kind": "dependency", "source": "origin/main", "branch": "tm/P", "repo": "api"},
                {"kind": "own-branch", "source": "tm/P", "branch": "tm/X", "repo": "api"},
                {"kind": "own-target", "source": "origin/main", "branch": "tm/S", "repo": "web"},
            ],
        },
        EventType.MERGES,
        IconState.DONE,
        "Branch synced",
        [
            "Dependency: `origin/main` into `tm/P` in api.",
            "Own base: `tm/P` into `tm/X` in api.",
            "Own target: `origin/main` into `tm/S` in web.",
        ],
    ),
    (
        "decision_add",
        {"question": "Which?"},
        EventType.DECISIONS,
        IconState.WAITING,
        "Decision raised",
        ["Which?"],
    ),
    (
        "decision_answer",
        {"option": "a"},
        EventType.DECISIONS,
        IconState.DONE,
        "Decision answered: a",
        [],
    ),
    ("decision_reopen", {}, EventType.DECISIONS, IconState.WAITING, "Decision reopened", []),
    (
        "decision_withdraw",
        {"reason": "moot"},
        EventType.DECISIONS,
        IconState.WITHDRAWN,
        "Decision withdrawn",
        ["moot"],
    ),
    (
        "decision_link",
        {"add": ["T1"], "remove": ["T2"]},
        EventType.DECISIONS,
        IconState.EDIT,
        "Decision holds changed",
        ["+ `T1`", "− `T2`"],
    ),
    (
        "finding add",
        {"number": 2, "severity": "minor"},
        EventType.FINDINGS,
        IconState.FINDINGS,
        "Finding 2 filed, minor",
        ["finding two"],
    ),
    (
        "finding open",
        {"number": 2, "answer": None},
        EventType.FINDINGS,
        IconState.FINDINGS,
        "Finding 2 reopened",
        [],
    ),
    (
        "finding closed",
        {"number": 2, "answer": "abc123"},
        EventType.FINDINGS,
        IconState.DONE,
        "Finding 2 closed",
        ["abc123"],
    ),
    (
        "finding disputed",
        {"number": 2, "answer": "not so"},
        EventType.FINDINGS,
        IconState.FINDINGS,
        "Finding 2 disputed",
        ["not so"],
    ),
    (
        "finding ruled",
        {"number": 2, "ruling": "dismissed", "decision": "decision-D4"},
        EventType.FINDINGS,
        IconState.DONE,
        "Finding 2 ruled dismissed",
        ["decision-D4"],
    ),
    (
        "finding ruled",
        {"number": 2, "ruling": "upheld", "decision": "decision-D4"},
        EventType.FINDINGS,
        IconState.FINDINGS,
        "Finding 2 ruled upheld",
        ["decision-D4"],
    ),
    (
        "finding ruled",
        {"number": 2, "ruling": None, "decision": "decision-D4"},
        EventType.FINDINGS,
        IconState.WAITING,
        "Finding 2 no longer ruled",
        ["decision-D4 reopened"],
    ),
    (
        "verification_run",
        {"passed": True, "count": 3},
        EventType.CHECKS,
        IconState.DONE,
        "Verification passed",
        ["3 checks."],
    ),
    (
        "verification_run",
        {"passed": False, "count": 3},
        EventType.CHECKS,
        IconState.FAILED,
        "Verification failed",
        ["3 checks."],
    ),
    (
        "condition met",
        {"idx": 0, "needs": "db up"},
        EventType.CHECKS,
        IconState.DONE,
        "Condition 0 met",
        ["db up"],
    ),
    (
        "condition unmet",
        {"idx": 0, "needs": "db up"},
        EventType.CHECKS,
        IconState.WAITING,
        "Condition 0 unmet",
        ["db up"],
    ),
    ("attachment_check", {}, EventType.CHECKS, IconState.DONE, "Attachments checked", []),
    ("plan_review_gate", {}, EventType.CHECKS, IconState.DONE, "Plan review gate", []),
    ("note add", {"number": 3}, EventType.NOTES, IconState.NOTE, "Note 3 added", ["note three"]),
    ("init", {}, EventType.EDITS, IconState.EDIT, "Estate initialized", []),
    (
        "import",
        {"format": "yaml", "file": "plan.yaml"},
        EventType.EDITS,
        IconState.EDIT,
        "Imported yaml",
        ["`plan.yaml`"],
    ),
    ("spec_add", {"title": "Ship it"}, EventType.EDITS, IconState.EDIT, "Spec added", ["Ship it"]),
    ("plan_add", {"title": "Plan it"}, EventType.EDITS, IconState.EDIT, "Plan added", ["Plan it"]),
    (
        "task_add",
        {"title": "Do it", "plan": "P1"},
        EventType.EDITS,
        IconState.EDIT,
        "Task added",
        ["Do it"],
    ),
    (
        "task update",
        {"priority": 7, "title": "x"},
        EventType.EDITS,
        IconState.EDIT,
        "Updated",
        ["`priority`", "`title`"],
    ),
    (
        "task depends",
        {"add": ["T2"], "remove": ["T3"]},
        EventType.EDITS,
        IconState.EDIT,
        "Dependencies changed",
        ["+ `T2`", "− `T3`"],
    ),
    (
        "task_move",
        {"from": "P1", "to": "P2"},
        EventType.EDITS,
        IconState.EDIT,
        "Moved from `P1` to `P2`",
        [],
    ),
    (
        "plan_move",
        {"from": "S1", "to": "S2"},
        EventType.EDITS,
        IconState.EDIT,
        "Moved from `S1` to `S2`",
        [],
    ),
    ("unarchive", {}, EventType.EDITS, IconState.EDIT, "Unarchived", []),
    (
        "task_supersede",
        {"superseded_by": "T9", "transfer_blocks": True},
        EventType.EDITS,
        IconState.SUPERSEDED,
        "Superseded by `T9`",
        [],
    ),
    ("section_set", {}, EventType.EDITS, IconState.EDIT, "Section objective set", []),
    ("section_append", {}, EventType.EDITS, IconState.EDIT, "Entry added to section objective", []),
    ("section_remove", {}, EventType.EDITS, IconState.EDIT, "Section objective removed", []),
    (
        "verification_add",
        {"type": "file_exists", "target": "a.py"},
        EventType.EDITS,
        IconState.EDIT,
        "Verification added",
        ["file_exists `a.py`"],
    ),
    (
        "verify remove",
        {"verification_id": 4},
        EventType.EDITS,
        IconState.EDIT,
        "Verification 4 removed",
        [],
    ),
    (
        "verify replace",
        {"verification_id": 4, "finding": 2, "type": "file_exists", "target": "a.py"},
        EventType.EDITS,
        IconState.EDIT,
        "Verification 4 replaced for finding #2",
        ["file_exists `a.py`"],
    ),
    (
        "condition_add",
        {"idx": 1, "needs": "db up", "stage": "claim"},
        EventType.EDITS,
        IconState.EDIT,
        "Condition 1 added",
        ["db up"],
    ),
    ("condition_remove", {"idx": 1}, EventType.EDITS, IconState.EDIT, "Condition 1 removed", []),
    ("attach", {"asset": "a.png"}, EventType.EDITS, IconState.EDIT, "Attached `a.png`", []),
    ("detach", {"asset": "a.png"}, EventType.EDITS, IconState.EDIT, "Detached `a.png`", []),
    ("config set", {"key": "a.b"}, EventType.EDITS, IconState.EDIT, "Config `a.b` set", []),
    ("config unset", {"key": "a.b"}, EventType.EDITS, IconState.EDIT, "Config `a.b` unset", []),
]


@pytest.mark.parametrize(("command", "payload", "type_", "state", "title", "body"), _READINGS)
def test_each_command_reads_as_its_type_icon_state_title_and_body(
    command: str,
    payload: dict[str, Any],
    type_: EventType,
    state: IconState,
    title: str,
    body: list[str],
) -> None:
    records = NodeRecords(findings={2: "finding two"}, notes={3: "note three"})

    view = _view(_row(command, "T1:objective", payload), records)

    assert (view["type"], view["state"], view["title"], view["body"]) == (
        type_,
        state,
        title,
        body,
    )


@pytest.mark.parametrize(
    ("command", "payload", "state"),
    [
        ("task defer", {"to": "DEFERRED"}, IconState.DEFERRED),
        ("task abandon", {"to": "ABANDONED"}, IconState.ABANDONED),
        ("task_supersede", {"superseded_by": "T9", "transfer_blocks": True}, IconState.SUPERSEDED),
        ("rollup", {"to": "ABANDONED"}, IconState.ABANDONED),
        ("rollup", {"to": "DEFERRED"}, IconState.DEFERRED),
    ],
)
def test_an_event_that_ends_a_node_draws_that_end_state(
    command: str, payload: dict[str, Any], state: IconState
) -> None:
    assert _view(_row(command, "T1", payload))["state"] == state


def test_a_custom_answer_reads_without_an_option_name() -> None:
    view = _view(_row("decision_answer", "T1", {"option": None}))

    assert view["title"] == "Decision answered"


def test_every_table_entry_has_a_reading() -> None:
    assert {r[0] for r in _READINGS} == set(WORDING)


def test_every_type_files_at_least_one_command() -> None:
    assert {kind for kind, _ in WORDING.values()} == set(EventType)


def test_a_finding_add_body_holds_the_findings_text_from_records() -> None:
    records = NodeRecords(findings={1: "other", 2: "drops the tenant check"})

    view = _view(_row("finding add", payload={"number": 2, "severity": "blocking"}), records)

    assert view["title"] == "Finding 2 filed, blocking"
    assert view["body"] == ["drops the tenant check"]


def test_a_note_add_body_holds_the_notes_text_from_records() -> None:
    records = NodeRecords(notes={1: "first", 2: "the gate ran twice"})

    view = _view(_row("note add", payload={"number": 2}), records)

    assert view["body"] == ["the gate ran twice"]


def test_a_rejecting_review_reads_the_findings_its_run_raised() -> None:
    rows = [
        _row("finding add", payload={"number": 1, "severity": "minor"}, id=1),
        _row("task start", payload={"action": "review", "agent": "r1"}, id=2),
        _row("finding add", payload={"number": 2, "severity": "blocking"}, id=3),
        _row("note add", payload={"number": 1}, id=4),
        _row("task review", payload={"event": "reject", "to": "REVIEWED"}, id=5),
    ]
    steps = steps_of([r.event for r in rows])
    records = NodeRecords(findings={1: "earlier", 2: "this round"}, notes={1: "n"}, steps=steps)

    view = _view(rows[4], records)

    assert (view["state"], view["title"], view["body"]) == (
        IconState.FINDINGS,
        "Review rejected",
        ["this round"],
    )


def _stepped() -> tuple[list[Row], NodeRecords]:
    rows = [
        _row("section_set", "T1:body", id=1),
        _row("task start", payload={"action": "implement", "agent": "i1"}, id=2),
        _row("note add", payload={"number": 1}, id=3),
        _row("task complete", payload={"event": "complete", "to": "IMPLEMENTED"}, id=4),
        _row("verification_run", payload={"passed": True, "count": 1}, id=5),
        _row("task start", payload={"action": "implement", "agent": "i2"}, id=6),
        _row("note add", payload={"number": 2}, id=7),
    ]
    return rows, NodeRecords(steps=steps_of([r.event for r in rows if r.event.target_id == "T1"]))


def test_run_is_the_step_open_on_the_node_when_the_row_was_written() -> None:
    rows, records = _stepped()

    runs = [_view(r, records)["run"] for r in rows]

    assert runs == [None, "h2", "h2", "h2", None, "h6", "h6"]


def test_a_second_start_reads_its_round_and_its_model() -> None:
    rows, records = _stepped()

    view = _view(rows[5], records)

    assert view["title"] == "Implement started, round 2"
    assert view["body"] == ["Claimed by `i2`."]


def test_a_round_counts_only_the_runs_of_its_own_step() -> None:
    rows = [
        _row("task start", payload={"action": "implement", "agent": "i1"}, id=1),
        _row("task complete", payload={"event": "complete", "to": "IMPLEMENTED"}, id=2),
        _row("task start", payload={"action": "review", "agent": "r1"}, id=3),
        _row("task review", payload={"event": "reject", "to": "REVIEWED"}, id=4),
        _row("task start", payload={"action": "review", "agent": "r2"}, id=5),
    ]
    records = NodeRecords(steps=steps_of([r.event for r in rows]))

    assert _view(rows[4], records)["title"] == "Review started, round 2"


def test_a_task_complete_names_the_step_it_closed() -> None:
    rows, records = _stepped()

    assert _view(rows[3], records)["title"] == "Implement closed"


def test_within_one_store_a_rows_run_follows_its_id_not_its_time() -> None:
    minute = timedelta(minutes=1)
    rows = [
        _row("task start", payload={"action": "fix", "agent": "f1"}, id=2, at=T0 + minute),
        _row("note add", payload={"number": 1}, id=3, at=T0),
        _row(
            "task complete", payload={"event": "complete", "to": "FIXED"}, id=4, at=T0 + 3 * minute
        ),
        _row("note add", payload={"number": 2}, id=5, at=T0 + 2 * minute),
    ]
    records = NodeRecords(steps=steps_of([r.event for r in rows]))

    assert [_view(r, records)["run"] for r in rows] == ["h2", "h2", "h2", None]


def test_a_row_whose_payload_lacks_a_key_its_wording_reads_reads_as_its_own_name() -> None:
    view = _view(_row("task_start", payload={"task": "T1"}))

    assert (view["type"], view["state"], view["title"], view["body"]) == (
        EventType.STEPS,
        IconState.EDIT,
        "task_start",
        [],
    )


def test_an_undone_claim_reads_outside_any_run() -> None:
    rows = [
        _row("task start", payload={"action": "implement", "agent": "i1"}, id=1),
        _row("task start undone", id=2),
    ]
    records = NodeRecords(steps=steps_of([r.event for r in rows]))

    views = [_view(r, records) for r in rows]

    assert [(v["title"], v["run"]) for v in views] == [
        ("Implement started", None),
        ("Claim undone", None),
    ]


def test_raw_is_the_ledger_row_as_json_and_ids_name_their_store() -> None:
    row = _row("task update", payload={"priority": 7}, id=42, store="a")

    view = _view(row)

    assert view["id"] == "a42"
    assert json.loads(view["raw"]) == {
        "id": 42,
        "timestamp": T0.isoformat(),
        "actor_id": "agent-1",
        "command": "task update",
        "target_id": "T1",
        "payload": {"priority": 7},
        "diff": {},
    }


def test_a_target_no_store_holds_reads_with_no_node() -> None:
    assert _view(_row("config set", "config", {"key": "a.b"}))["node"] is None
    assert _view(_row("import", None, {"format": "yaml", "file": "p.yaml"}))["node"] is None


class Estate:
    def __init__(self, root: Path) -> None:
        self.root = root
        db = self.db = DatabaseManager(root / ".taskmanager")
        db.init_all()
        self.nodes = NodeRepository(db)
        self.jobs = JobRepository(db)
        self.cache = CacheRepository(db)
        self.builder = SnapshotBuilder(self.nodes, RuntimeRepository(db), self.jobs)
        self.ledger = LedgerRepository(db)
        self.assets = root / ".taskmanager" / "assets"

    def add(self, node_id: str, kind: NodeKind = NodeKind.TASK, parent: str | None = None) -> None:
        status = Status.DONE if kind != NodeKind.DECISION else "OPEN"
        self.nodes.save_node(
            Node.model_validate(
                {
                    "id": node_id,
                    "kind": kind,
                    "title": node_id,
                    "status": status,
                    "created_at": T0 - timedelta(days=30),
                }
            )
        )
        if parent is not None:
            self.nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )

    def write(
        self, minute: int, command: str, target: str, payload: dict[str, Any] | None = None
    ) -> None:
        self.ledger._insert(
            LedgerEvent(
                timestamp=T0 + timedelta(minutes=minute),
                actor_id="a1",
                command=command,
                target_id=target,
                payload=payload or {},
            )
        )

    def hot(self) -> Stores:
        view = DisplayView(self.builder, self.cache, 300)
        return view, BodyRepos(self.nodes, self.jobs, self.cache, 300, self.assets)

    def close(self) -> None:
        self.db.close()

    def events(self, *, uncapped: bool = False, **window: Any) -> dict[str, Any]:
        cold = archive_stores(self.root, self.cache, 300, self.assets)
        try:
            return events_in(Window(**window), self.hot(), cold, uncapped=uncapped)
        finally:
            close_stores(cold)


@pytest.fixture(scope="session")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("schema")
    with DatabaseManager(root / ".taskmanager") as db:
        db.init_all()
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


def clone(template: Path, dest: Path) -> Path:
    shutil.copytree(template, dest, symlinks=True, dirs_exist_ok=True)
    return dest


@pytest.fixture
def estate(schema_template: Path, tmp_path: Path) -> Generator[Estate]:
    found = Estate(clone(schema_template, tmp_path))
    found.add("S1", NodeKind.SPEC)
    found.add("P1", NodeKind.PLAN, parent="S1")
    found.add("T1", parent="P1")
    found.add("S2", NodeKind.SPEC)
    found.add("T2", parent="S2")
    yield found
    found.close()


def _seen(found: dict[str, Any]) -> list[tuple[str | None, str]]:
    return [(e["node"], e["cmd"]) for e in found["events"]]


def test_from_drops_a_row_written_before_it(estate: Estate) -> None:
    estate.write(1, "task update", "T1")
    estate.write(3, "task reset", "T1")

    found = estate.events(from_=T0 + timedelta(minutes=2))

    assert _seen(found) == [("T1", "task reset")]


def test_to_drops_a_row_written_after_it(estate: Estate) -> None:
    estate.write(1, "task update", "T1")
    estate.write(3, "task reset", "T1")

    found = estate.events(to=T0 + timedelta(minutes=2))

    assert _seen(found) == [("T1", "task update")]


def test_node_keeps_only_that_nodes_rows_and_its_sections(estate: Estate) -> None:
    estate.write(1, "task update", "T1")
    estate.write(2, "section_set", "T1:body")
    estate.write(3, "task update", "P1")

    found = estate.events(node="P1")

    assert _seen(found) == [("P1", "task update")]
    assert _seen(estate.events(node="T1")) == [("T1", "section_set"), ("T1", "task update")]


def test_subtree_keeps_the_rows_of_every_node_under_the_named_one(estate: Estate) -> None:
    estate.write(1, "task update", "T1")
    estate.write(2, "task update", "P1")
    estate.write(3, "task update", "T2")

    found = estate.events(node="S1", subtree=True)

    assert _seen(found) == [("P1", "task update"), ("T1", "task update")]


def test_types_keeps_only_rows_of_the_named_types(estate: Estate) -> None:
    estate.write(1, "note add", "T1", {"number": 1})
    estate.write(2, "task update", "T1")

    found = estate.events(types=frozenset({EventType.NOTES}))

    assert _seen(found) == [("T1", "note add")]


def test_specs_keeps_only_rows_under_the_named_specs_decisions_included(estate: Estate) -> None:
    estate.add("decision-d", NodeKind.DECISION)
    estate.nodes.add_relation(
        NodeRelation(source_id="T1", target_id="decision-d", relation_type=RelationType.DEPENDS_ON)
    )
    estate.write(1, "task update", "T1")
    estate.write(2, "task update", "T2")
    estate.write(3, "decision_add", "decision-d", {"question": "Which?"})

    found = estate.events(specs=frozenset({"S1"}))

    assert _seen(found) == [("decision-d", "decision_add"), ("T1", "task update")]


def test_a_decision_files_under_its_subjects_spec_before_its_holders(estate: Estate) -> None:
    estate.nodes.save_node(
        Node.model_validate(
            {
                "id": "decision-s",
                "kind": NodeKind.DECISION,
                "title": "Which?",
                "status": "OPEN",
                "frontmatter": {"decision": {"subject": "T2"}},
            }
        )
    )
    estate.nodes.add_relation(
        NodeRelation(source_id="T1", target_id="decision-s", relation_type=RelationType.DEPENDS_ON)
    )
    estate.write(1, "decision_add", "decision-s", {"question": "Which?"})

    assert _seen(estate.events(specs=frozenset({"S2"}))) == [("decision-s", "decision_add")]
    assert _seen(estate.events(specs=frozenset({"S1"}))) == []


def test_a_decision_without_a_subject_files_under_the_spec_of_the_node_that_raised_it(
    estate: Estate,
) -> None:
    estate.nodes.save_node(
        Node.model_validate(
            {
                "id": "decision-r",
                "kind": NodeKind.DECISION,
                "title": "Which?",
                "status": "OPEN",
                "frontmatter": {"decision": {"raised_by": "T1"}},
            }
        )
    )
    estate.nodes.add_relation(
        NodeRelation(source_id="T2", target_id="decision-r", relation_type=RelationType.DEPENDS_ON)
    )
    estate.write(1, "decision_add", "decision-r", {"question": "Which?"})

    assert _seen(estate.events(specs=frozenset({"S1"}))) == [("decision-r", "decision_add")]
    assert _seen(estate.events(specs=frozenset({"S2"}))) == []


def test_a_window_with_no_cap_returns_every_event(estate: Estate) -> None:
    with estate.ledger.db.get_ledger_connection() as conn:
        conn.executemany(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES (?, 'a1', 'task update', 'T1', '{}', '{}')",
            [((T0 + timedelta(seconds=i)).isoformat(),) for i in range(MAX_EVENTS + 3)],
        )
        conn.commit()

    found = estate.events(uncapped=True)

    assert found["total"] == len(found["events"]) == MAX_EVENTS + 3


def test_a_window_returns_newest_first_at_most_the_cap_with_the_true_total(
    estate: Estate,
) -> None:
    with estate.ledger.db.get_ledger_connection() as conn:
        conn.executemany(
            "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
            "diff_json) VALUES (?, 'a1', 'task update', 'T1', '{}', '{}')",
            [((T0 + timedelta(seconds=i)).isoformat(),) for i in range(MAX_EVENTS + 3)],
        )
        conn.commit()

    found = estate.events()

    assert found["total"] == MAX_EVENTS + 3
    assert len(found["events"]) == MAX_EVENTS
    times = [e["t"] for e in found["events"]]
    assert times == sorted(times, reverse=True)
    assert times[0] == (T0 + timedelta(seconds=MAX_EVENTS + 2)).isoformat()


@pytest.fixture
def archived(estate: Estate) -> Estate:
    """S1's subtree archived, with rows from both stores interleaved in time."""
    estate.write(1, "task start", "T1", {"action": "implement", "agent": "i1"})
    estate.write(2, "section_set", "T1:body")
    estate.write(3, "task complete", "T1", {"event": "complete", "to": "IMPLEMENTED"})
    estate.write(4, "section_set", "T1:notes")
    estate.write(2, "task update", "T2")
    archive_spec(estate.root, "S1")
    return estate


def test_both_stores_merge_by_time_then_store_then_id(archived: Estate) -> None:
    found = archived.events()

    assert [(e["id"][0], e["cmd"], e["node"]) for e in found["events"]] == [
        ("h", "section_set", "T1"),
        ("a", "task complete", "T1"),
        ("h", "task update", "T2"),
        ("h", "section_set", "T1"),
        ("a", "task start", "T1"),
    ]


def test_an_archived_nodes_hot_section_rows_land_on_it_and_its_run(archived: Estate) -> None:
    found = archived.events(node="S1", subtree=True)

    rows = {e["cmd"] + (e["raw"] and json.loads(e["raw"])["target_id"]): e for e in found["events"]}
    start = rows["task startT1"]
    assert start["id"].startswith("a")
    assert rows["section_setT1:body"]["node"] == "T1"
    assert rows["section_setT1:body"]["run"] == start["id"]
    assert rows["task completeT1"]["run"] == start["id"]
    assert rows["section_setT1:notes"]["run"] is None
    assert len(found["events"]) == 4


def test_a_hot_row_falls_in_an_archived_run_by_time_not_by_id(estate: Estate) -> None:
    for _ in range(3):
        estate.write(0, "task update", "T2")
    estate.write(1, "task start", "T1", {"action": "implement", "agent": "i1"})
    estate.write(2, "section_set", "T1:body")
    estate.write(3, "task complete", "T1", {"event": "complete", "to": "IMPLEMENTED"})
    archive_spec(estate.root, "S1")

    [section] = estate.events(types=frozenset({EventType.EDITS}), node="T1")["events"]

    assert section["id"] == "h5"
    assert section["run"] == "a1"


def test_records_from_both_stores_fill_finding_and_note_bodies(estate: Estate) -> None:
    estate.nodes.add_finding(
        Finding(node_id="T1", severity=Severity.BLOCKING, at="a.py:1", breaks="loses the row")
    )
    estate.nodes.add_note(Note(node_id="T2", text="ran twice"))
    estate.write(1, "finding add", "T1", {"number": 1, "severity": "blocking"})
    estate.write(2, "note add", "T2", {"number": 1})
    archive_spec(estate.root, "S1")

    found = estate.events()

    assert [(e["id"][0], e["body"]) for e in found["events"]] == [
        ("h", ["ran twice"]),
        ("a", ["loses the row"]),
    ]
