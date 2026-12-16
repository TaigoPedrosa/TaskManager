import json
import sqlite3
from pathlib import Path

from support.closing import closed_with_test

from taskmanager.core.enums import NodeKind
from taskmanager.core.failed_decision import FAILED_OPTION, failed_question
from taskmanager.core.models import Node
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import STATE_MIGRATIONS


def _decision(subject: str | None, keys: list[str], answered: str | None = None) -> dict:
    return {
        "options": [{"key": k, "label": k, "description": "", "effect": "none"} for k in keys],
        "raised_by": "T1",
        "subject": subject,
        "answer": {"option": answered} if answered else None,
    }


def test_a_failed_decisions_investigate_option_and_answer_are_keyed_reopen(estate: Path) -> None:
    repo = NodeRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))
    for node_id, data in {
        "failed-open": _decision("T1", ["abandon", "investigate"]),
        "failed-answered": _decision("T1", ["abandon", "investigate"], "investigate"),
        "failed-abandoned": _decision("T1", ["abandon", "investigate"], "abandon"),
        "other": _decision("T2", ["go", "investigate"]),
        "raised-elsewhere": {
            **_decision("T1", ["abandon", "investigate"]),
            "raised_by": "T2",
        },
        "stranded": _decision(None, ["abandon", "investigate", "defer"]),
    }.items():
        repo.save_node(
            Node(id=node_id, kind=NodeKind.DECISION, title=node_id, frontmatter={"decision": data})
        )
    conn = sqlite3.connect(estate / ".taskmanager" / "state.db")
    try:
        step = STATE_MIGRATIONS[23]
        assert callable(step)
        done = step(conn)
        conn.commit()
        stored = {
            i: json.loads(f)["decision"]
            for i, f in conn.execute(
                "SELECT id, frontmatter_json FROM nodes WHERE kind = 'decision'"
            )
        }
        indexed = conn.execute(
            "SELECT frontmatter_text FROM nodes_fts WHERE node_id = 'failed-open'"
        ).fetchone()[0]
    finally:
        conn.close()

    keys = {i: [o["key"] for o in d["options"]] for i, d in stored.items()}
    assert keys["failed-open"] == ["abandon", "reopen"]
    assert stored["failed-answered"]["answer"]["option"] == "reopen"
    assert stored["failed-abandoned"]["answer"]["option"] == "abandon"
    assert keys["other"] == ["go", "investigate"]
    assert keys["raised-elsewhere"] == ["abandon", "investigate"]
    assert keys["stranded"] == ["abandon", "investigate", "defer"]
    assert '"key": "reopen"' in indexed and '"key": "investigate"' not in indexed
    assert sorted(done.lines) == [
        "failed-abandoned: the option keyed investigate is keyed reopen",
        "failed-answered: the option keyed investigate is keyed reopen",
        "failed-open: the option keyed investigate is keyed reopen",
    ]


def test_a_restored_export_keys_a_failed_decisions_investigate_option_reopen() -> None:
    from taskmanager.cli.commands.restore import _drop_retired

    failed = {"id": "d1", "frontmatter": {"decision": _decision("T1", ["abandon", "investigate"])}}
    other = {"id": "d2", "frontmatter": {"decision": _decision("T2", ["go", "investigate"])}}
    still_open = {
        "id": "d3",
        "status": "OPEN",
        "title": "T1 failed: abandon, or investigate?",
        "frontmatter": {"decision": _decision("T1", ["abandon", "investigate"])},
    }

    lines = _drop_retired([failed, other, still_open])

    assert [o["key"] for o in failed["frontmatter"]["decision"]["options"]] == [
        "abandon",
        "reopen",
    ]
    assert [o["key"] for o in other["frontmatter"]["decision"]["options"]] == ["go", "investigate"]
    assert still_open["frontmatter"]["decision"]["options"] == [FAILED_OPTION]
    assert still_open["frontmatter"]["decision"]["custom_effect"] == "reopen"
    assert still_open["title"] == failed_question("T1")
    assert lines == [
        "keyed the investigate option of 2 failed decision(s) reopen",
        "gave 1 open failed decision(s) the investigate option",
    ]
