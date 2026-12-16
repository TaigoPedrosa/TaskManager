"""State step 0007, `tm restore` and `tm decision reopen` give each open failed decision tm raised
offering `abandon` and `reopen` what tm raises now: `investigate`, a custom answer that reopens,
and the question tm asks now. Every other decision stays as it is."""

import copy
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from support.closing import closed_with_test
from support.owned import owned_args
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.failed_decision import FAILED_OPTION, failed_question
from taskmanager.core.models import Node
from taskmanager.core.status import DecisionStatus
from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import as_current_failed_decision

runner = CliRunner()
STEP = "0007_failed_decision_investigates"
PLAN = "S1-P1"
NODE = f"{PLAN}-t"
ANSWERED = "decision-failed-answered"
WITHDRAWN = "decision-failed-withdrawn"
HAND = "decision-by-hand"
STRANDED = "decision-stranded"
SCHEMA_10 = "decision-failed-schema-10"
ANSWER = {
    "option": "reopen",
    "text": "retry it",
    "rationale": "",
    "answered_by": "owner",
    "answered_at": "2026-12-01T10:00:00Z",
}
REACH = "each dependent and every node that waits on one"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(
        root,
        *("task", "add", "t", "--plan", PLAN, "--slug", "t", "--repo", "core"),
        *("--set", 'declared_files=["t.py"]', "--no-review", "--no-fix"),
    )
    ok(root, "config", "set", "max_step_failures", "1")
    ok(root, "config", "set", "max_investigations", "0")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    return copied("state-step-failed-decision-investigates", build, tmp_path / "estate")


def _option(key: str, label: str, description: str, effect: str) -> dict[str, Any]:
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
    raised_by: str | None,
    subject: str | None,
    *,
    answer: dict[str, Any] | None = None,
    custom_effect: str = "reopen",
) -> dict[str, Any]:
    return {
        "options": options,
        "allow_custom": True,
        "raised_by": raised_by,
        "answer": answer,
        "withdrawn_reason": "",
        "withdrawn_by": None,
        "withdrawn_at": None,
        "subject": subject,
        "custom_effect": custom_effect,
        "findings": [],
    }


_ABANDON = _option(
    "abandon",
    "Abandon it",
    "The work is dropped; anything depending on it gets its own ruling.",
    "abandon",
)


def _old_failed(node_id: str, answer: dict[str, Any] | None = None) -> dict[str, Any]:
    """As `open_failed_decision` of 0.3.31 writes it."""
    reopen = _option(
        "reopen",
        (
            "Reopen: back to the work, review, landing and failed-step counts cleared, "
            "the investigation count kept"
        ),
        "This answer becomes its note.",
        "reopen",
    )
    return _decision([_ABANDON, reopen], node_id, node_id, answer=answer)


def _schema_10_failed(node_id: str) -> dict[str, Any]:
    """As `open_failed_decision` of 0.3.26 writes it."""
    investigate = _option(
        "investigate",
        "Investigate and reopen it",
        "It goes back to the start of its cycle with this answer as its note.",
        "reopen",
    )
    return _decision([_ABANDON, investigate], node_id, node_id)


def _stranded(subject: str) -> dict[str, Any]:
    """As `open_stranded_decision` writes it now."""
    return _decision(
        [
            _option(
                "drop_edge",
                "Drop the edge",
                f"Each dependent stops waiting on {subject} and anything under it.",
                "drop_edge",
            ),
            _option("defer", "Defer the dependents", REACH, "defer_with_dependents"),
            _option("abandon", "Abandon the dependents", REACH, "abandon_with_dependents"),
        ],
        subject,
        subject,
        custom_effect="none",
    )


def _hand() -> dict[str, Any]:
    return _decision(
        [
            _option("abandon", "Drop it", "", "abandon"),
            _option("reopen", "Try again", "", "reopen"),
        ],
        "S1",
        None,
        custom_effect="none",
    )


def _others() -> dict[str, tuple[str, dict[str, Any], DecisionStatus]]:
    return {
        ANSWERED: (
            "S1-P1-a failed: abandon, or reopen?",
            _old_failed("S1-P1-a", ANSWER),
            DecisionStatus.ANSWERED,
        ),
        WITHDRAWN: (
            "S1-P1-w failed: abandon, or reopen?",
            _old_failed("S1-P1-w"),
            DecisionStatus.WITHDRAWN,
        ),
        HAND: ("Drop it, or try again?", _hand(), DecisionStatus.OPEN),
        STRANDED: (
            "S1-P1-s was ABANDONED: drop the edge, defer, or abandon the dependents?",
            _stranded("S1-P1-s"),
            DecisionStatus.OPEN,
        ),
    }


def _repo(root: Path) -> NodeRepository:
    return NodeRepository(closed_with_test(DatabaseManager(root / ".taskmanager")))


def _store(root: Path, decisions: dict[str, tuple[str, dict[str, Any], DecisionStatus]]) -> None:
    repo = _repo(root)
    for node_id, (title, data, status) in decisions.items():
        repo.save_node(
            Node(
                id=node_id,
                kind=NodeKind.DECISION,
                title=title,
                status=status,
                frontmatter={"decision": data},
            )
        )


def _failed(root: Path) -> str:
    """`NODE` failed with no investigation left, its failed decision put back in the shape
    0.3.31 wrote, and that decision's id."""
    claim = ok(root, "task", "start", NODE, "--agent", "agent-a", "--session", "sess-1")
    assert yaml.safe_load(claim.stdout)["action"] == "implement"
    ok(root, "task", "release", NODE)
    listed = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    (decision_id,) = [d["id"] for d in listed if d["title"] == failed_question(NODE)]
    repo = _repo(root)
    node = repo.get_node(decision_id)
    assert node is not None
    node.title = f"{NODE} failed: abandon, or reopen?"
    node.frontmatter["decision"] = _old_failed(NODE)
    repo.save_node(node)
    return decision_id


def _state(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(root / ".taskmanager" / "state.db")


def _rows(root: Path) -> dict[str, tuple[tuple[Any, ...], tuple[Any, ...]]]:
    """Each decision's whole `nodes` row and whole `nodes_fts` row."""
    with closing(_state(root)) as conn:
        ids = [i for (i,) in conn.execute("SELECT id FROM nodes WHERE kind = 'decision'")]
        return {
            i: (
                conn.execute("SELECT * FROM nodes WHERE id = ?", (i,)).fetchone(),
                conn.execute("SELECT * FROM nodes_fts WHERE node_id = ?", (i,)).fetchone(),
            )
            for i in ids
        }


def _migrate(root: Path) -> None:
    with closing(_state(root)) as conn:
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (STEP,))
        conn.commit()
    ok(root, "db", "migrate")


def _step() -> state_registry.Step:
    return next(s for s in state_registry.steps() if s.name == STEP)


def _shown(root: Path, decision_id: str) -> tuple[str, dict[str, Any]]:
    doc = json.loads(ok(root, "decision", "get", decision_id, "--json").stdout)
    return doc["title"], doc["decision"]


def test_the_step_rewrites_the_open_failed_decision_of_the_old_shape_and_nothing_else(
    root: Path,
) -> None:
    failed = _failed(root)
    _store(root, _others())
    before = _rows(root)

    _migrate(root)

    after = _rows(root)
    with closing(_state(root)) as conn:
        title, raw = conn.execute(
            "SELECT title, frontmatter_json FROM nodes WHERE id = ?", (failed,)
        ).fetchone()
        indexed = conn.execute(
            "SELECT title, frontmatter_text FROM nodes_fts WHERE node_id = ?", (failed,)
        ).fetchone()
    decision = json.loads(raw)["decision"]
    assert decision["options"] == [FAILED_OPTION]
    assert decision["custom_effect"] == "reopen"
    assert title == failed_question(NODE)
    assert indexed == (title, raw)
    for node_id in _others():
        assert after[node_id] == before[node_id], node_id

    with closing(_state(root)) as conn:
        changes = conn.total_changes
        _step().apply(conn)
        assert conn.total_changes == changes
        conn.commit()
    assert _rows(root) == after


def test_the_rewritten_decision_answered_investigate_grants_the_investigation(
    root: Path,
) -> None:
    failed = _failed(root)
    _migrate(root)

    ok(root, "decision", "answer", failed, "--option", "investigate")

    doc = json.loads(ok(root, "task", "get", NODE, "--json").stdout)
    assert doc["status"] == "FAILED" and doc["resume_at"] is not None
    claim = ok(root, "task", "start", NODE, "--agent", "agent-a", "--session", "sess-1")
    assert yaml.safe_load(claim.stdout)["action"] == "investigate"


def test_a_decision_whose_frontmatter_does_not_parse_is_left_and_the_step_recorded(
    root: Path,
) -> None:
    failed = _failed(root)
    _store(root, _others())
    with closing(_state(root)) as conn:
        conn.execute("UPDATE nodes SET frontmatter_json = '{not json' WHERE id = ?", (HAND,))
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (STEP,))
        conn.commit()
        state_registry.apply(conn, _step())
        conn.commit()
        unread = conn.execute("SELECT frontmatter_json FROM nodes WHERE id = ?", (HAND,))
        assert unread.fetchone() == ("{not json",)
        assert STEP in state_registry.applied_names(conn)
    assert _shown(root, failed)[1]["options"] == [FAILED_OPTION]


def test_a_restored_export_taken_before_the_step_gives_both_open_failed_decisions_the_new_shape(
    root: Path, tmp_path: Path
) -> None:
    failed = _failed(root)
    _store(
        root,
        _others()
        | {
            SCHEMA_10: (
                "S1-P1-o failed: abandon, or investigate?",
                _schema_10_failed("S1-P1-o"),
                DecisionStatus.OPEN,
            )
        },
    )
    ok(root, "export", str(tmp_path / "export"))
    exported = {
        d["id"]: d
        for d in json.loads((tmp_path / "export" / "_decisions.json").read_text())["decisions"]
    }
    dest = based(tmp_path / "restored")

    restored = ok(dest, "restore", str(tmp_path / "export"))

    assert "gave 2 open failed decision(s) the investigate option" in restored.output
    for node_id, subject in ((failed, NODE), (SCHEMA_10, "S1-P1-o")):
        title, decision = _shown(dest, node_id)
        assert title == failed_question(subject)
        assert decision["options"] == [FAILED_OPTION]
        assert decision["custom_effect"] == "reopen"
    for node_id in _others():
        title, decision = _shown(dest, node_id)
        assert title == exported[node_id]["title"]
        assert {"decision": decision} == exported[node_id]["frontmatter"], node_id


def test_reopen_gives_an_old_failed_decision_the_new_shape_and_leaves_any_other(
    root: Path,
) -> None:
    _store(root, _others())
    ok(root, "decision", "withdraw", HAND)
    hand_before = _shown(root, HAND)

    ok(root, "decision", "reopen", ANSWERED)
    ok(root, "decision", "reopen", HAND)

    title, decision = _shown(root, ANSWERED)
    assert title == failed_question("S1-P1-a")
    assert [o["key"] for o in decision["options"]] == ["investigate"]
    assert decision["answer"] is None
    hand_title, hand = _shown(root, HAND)
    assert hand_title == hand_before[0]
    assert hand["options"] == hand_before[1]["options"]


def test_a_decision_raised_by_another_node_with_the_old_keys_is_left_alone() -> None:
    raised_elsewhere = {"decision": _old_failed("S1-P1-t") | {"raised_by": "S1-P1-x"}}
    kept = copy.deepcopy(raised_elsewhere)

    assert not as_current_failed_decision(raised_elsewhere)
    assert raised_elsewhere == kept
