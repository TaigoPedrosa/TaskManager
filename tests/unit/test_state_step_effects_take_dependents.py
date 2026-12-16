"""State step 0006 and `tm restore` give each open stranded decision, and each open wait cycle
decision tm raised, the options tm raises now, whose defer and abandon take what waits along;
every other decision stays as it is."""

import copy
import json
import sqlite3
from pathlib import Path
from typing import Any

from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import DecisionStatus
from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import retarget_tm_decision

STEP = "0006_effects_take_dependents"
STRANDED = "decision-stranded-t1"
CYCLE = "decision-wait-cycle-0123456789ab-1"
ANSWERED = "decision-stranded-t4"
HAND_CYCLE = "decision-wait-cycle-landing"
HAND_DEFER = "decision-later"
REACH = "each dependent and every node that waits on one"
ANSWER = {
    "option": "defer",
    "text": "",
    "rationale": "",
    "answered_by": "owner",
    "answered_at": "2026-12-01T10:00:00Z",
}


def _option(key: str, label: str, description: str = "", effect: str = "none") -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "description": description,
        "recommended": False,
        "effect": effect,
        "ruling": None,
    }


def _decision(
    options: list[dict[str, Any]],
    raised_by: str,
    subject: str | None,
    answer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "decision": {
            "options": options,
            "allow_custom": True,
            "raised_by": raised_by,
            "answer": answer,
            "withdrawn_reason": "",
            "withdrawn_by": None,
            "withdrawn_at": None,
            "subject": subject,
            "custom_effect": "none",
            "findings": [],
        }
    }


def _stranded(subject: str, answer: dict[str, Any] | None = None) -> dict[str, Any]:
    """As `open_stranded_decision` of 0.3.31 writes it."""
    return _decision(
        [
            _option(
                "drop_edge",
                "Drop the edge",
                f"Each dependent stops waiting on {subject}.",
                "drop_edge",
            ),
            _option("defer", "Defer the dependents", effect="defer"),
            _option("abandon", "Abandon the dependents", effect="abandon"),
        ],
        raised_by=subject,
        subject=subject,
        answer=answer,
    )


def _cycle(task: str, waits_for: str) -> dict[str, Any]:
    """As `escalate_wait_knots` of 0.3.31 writes it."""
    return _decision(
        [
            _option(
                "defer",
                f"Defer {task}",
                f"it leaves S's count; reopen it once {waits_for} lands",
                "defer",
            ),
            _option(
                "wait",
                "Keep waiting",
                "nothing moves until an edge, a deferral or a landing breaks the cycle",
            ),
        ],
        raised_by=task,
        subject=task,
    )


def _five() -> dict[str, tuple[dict[str, Any], DecisionStatus]]:
    return {
        STRANDED: (_stranded("T1"), DecisionStatus.OPEN),
        CYCLE: (_cycle("T2", "T3"), DecisionStatus.OPEN),
        ANSWERED: (_stranded("T4", ANSWER), DecisionStatus.ANSWERED),
        HAND_CYCLE: (
            _decision(
                [
                    _option("defer", "Defer T2", "reopen it once T3 lands", "defer"),
                    _option("wait", "Keep waiting"),
                ],
                raised_by="S",
                subject="T2",
            ),
            DecisionStatus.OPEN,
        ),
        HAND_DEFER: (
            _decision(
                [_option("defer", "Defer it", "later", "defer"), _option("go", "Go on")],
                raised_by="S",
                subject=None,
            ),
            DecisionStatus.OPEN,
        ),
    }


def _store(root: Path) -> None:
    repo = NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))
    for node_id, (frontmatter, status) in _five().items():
        repo.save_node(
            Node(
                id=node_id,
                kind=NodeKind.DECISION,
                title=node_id,
                status=status,
                frontmatter=frontmatter,
            )
        )


def _state(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(root / ".taskmanager" / "state.db")


def _stored(root: Path) -> dict[str, tuple[str, str]]:
    """Each decision's `frontmatter_json` and search row `frontmatter_text`."""
    conn = _state(root)
    try:
        return {
            node_id: (raw, text)
            for node_id, raw, text in conn.execute(
                "SELECT n.id, n.frontmatter_json, f.frontmatter_text FROM nodes n "
                "JOIN nodes_fts f ON f.node_id = n.id WHERE n.kind = 'decision'"
            )
        }
    finally:
        conn.close()


def _migrate(root: Path) -> None:
    conn = _state(root)
    try:
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (STEP,))
        conn.commit()
    finally:
        conn.close()
    done = CliRunner().invoke(app, ["db", "migrate", "-C", str(root)])
    assert done.exit_code == 0, done.output


def _applied(root: Path) -> bool:
    conn = _state(root)
    try:
        held = conn.execute("SELECT 1 FROM state_steps_applied WHERE name = ?", (STEP,))
        return held.fetchone() is not None
    finally:
        conn.close()


def _options(frontmatter: str) -> list[dict[str, Any]]:
    options: list[dict[str, Any]] = json.loads(frontmatter)["decision"]["options"]
    return options


def test_the_step_rewrites_the_open_stranded_and_cycle_decisions_and_nothing_else(
    fresh_estate: Path,
) -> None:
    _store(fresh_estate)
    before = _stored(fresh_estate)

    _migrate(fresh_estate)

    after = _stored(fresh_estate)
    for node_id in (STRANDED, CYCLE):
        raw, text = after[node_id]
        assert raw == text
        assert raw != before[node_id][0]
    stranded = {
        o["key"]: (o["label"], o["description"], o["effect"]) for o in _options(after[STRANDED][0])
    }
    assert stranded == {
        "drop_edge": (
            "Drop the edge",
            "Each dependent stops waiting on T1 and anything under it.",
            "drop_edge",
        ),
        "defer": ("Defer the dependents", REACH, "defer_with_dependents"),
        "abandon": ("Abandon the dependents", REACH, "abandon_with_dependents"),
    }
    defer, wait = _options(after[CYCLE][0])
    assert (defer["label"], defer["description"], defer["effect"]) == (
        "Defer T2 and what waits on it",
        (
            "it and every node that waits on it leave their containers' counts; "
            "reopen each once T3 lands"
        ),
        "defer_with_dependents",
    )
    assert wait == _cycle("T2", "T3")["decision"]["options"][1]
    for node_id in (ANSWERED, HAND_CYCLE, HAND_DEFER):
        assert after[node_id] == before[node_id]
    shown = CliRunner().invoke(app, ["decision", "get", CYCLE, "--yaml", "-C", str(fresh_estate)])
    assert shown.exit_code == 0, shown.output
    assert "defer_with_dependents" in shown.output


def test_a_decision_whose_frontmatter_does_not_parse_is_left_and_the_step_recorded(
    fresh_estate: Path,
) -> None:
    _store(fresh_estate)
    conn = _state(fresh_estate)
    try:
        conn.execute("UPDATE nodes SET frontmatter_json = '{not json' WHERE id = ?", (STRANDED,))
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (STEP,))
        state_registry.apply(conn, next(s for s in state_registry.steps() if s.name == STEP))
        conn.commit()
    finally:
        conn.close()

    stored = _stored(fresh_estate)
    assert stored[STRANDED][0] == "{not json"
    assert _options(stored[CYCLE][0])[0]["effect"] == "defer_with_dependents"
    assert _applied(fresh_estate)


def test_a_restored_export_taken_before_the_step_holds_what_the_step_writes(
    fresh_estate: Path, tmp_path: Path
) -> None:
    _store(fresh_estate)
    runner = CliRunner()
    exported = runner.invoke(app, ["export", str(tmp_path / "export"), "-C", str(fresh_estate)])
    assert exported.exit_code == 0, exported.output
    _migrate(fresh_estate)

    restored = runner.invoke(
        app, ["restore", str(tmp_path / "export"), "-C", str(tmp_path / "restored")]
    )

    assert restored.exit_code == 0, restored.output
    assert "gave 2 open stranded or wait cycle decision(s)" in restored.output
    migrated = _stored(fresh_estate)
    rebuilt = _stored(tmp_path / "restored")
    assert set(rebuilt) == set(_five())
    for node_id in _five():
        assert json.loads(rebuilt[node_id][0]) == json.loads(migrated[node_id][0]), node_id


def test_a_withdrawn_decision_and_a_cycle_defer_it_cannot_read_are_left_alone() -> None:
    withdrawn = _stranded("T1")
    withdrawn["decision"]["withdrawn_at"] = "2026-12-01T10:00:00Z"
    unread = _cycle("T2", "T3")
    unread["decision"]["options"][0]["description"] = "it leaves S's count"
    kept = copy.deepcopy([withdrawn, unread])

    assert not retarget_tm_decision(STRANDED, withdrawn)
    assert not retarget_tm_decision(CYCLE, unread)
    assert [withdrawn, unread] == kept


def test_a_decision_already_in_the_new_shape_is_not_counted_again() -> None:
    stranded, cycle = _stranded("T1"), _cycle("T2", "T3")
    assert retarget_tm_decision(STRANDED, stranded)
    assert retarget_tm_decision(CYCLE, cycle)

    assert not retarget_tm_decision(STRANDED, stranded)
    assert not retarget_tm_decision(CYCLE, cycle)


def test_a_hand_raised_decision_with_the_stranded_keys_and_no_subject_is_left_alone() -> None:
    unowned = _stranded("T1")
    unowned["decision"]["raised_by"] = None
    unowned["decision"]["subject"] = None
    kept = copy.deepcopy(unowned)

    assert not retarget_tm_decision("decision-dependents", unowned)
    assert unowned == kept
