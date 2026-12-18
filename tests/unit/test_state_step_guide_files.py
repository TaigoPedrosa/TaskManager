"""State step 0008 moves the sections of node `guide` into `.taskmanager/guides/<role>.md`, reads
their history as guide events and removes the node with every row that names it."""

import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import sqlite_vec  # type: ignore[import-untyped]
from click.testing import Result
from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from support.closing import closed_with_test
from support.owned import owned_args
from support.schemas import without_step
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.models import Node
from taskmanager.core.status import Status
from taskmanager.db import state_registry
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import guides

runner = CliRunner()
STEP = "0008_guide_files"
GUIDE = "guide"
CHILD = "guide-P1"
IMPLEMENT = "Run the gate before closing.\n"
FIX = "Answer each finding.\n"
VERB = "Name the verb.\n"

# The tables whose rows name a node, by the columns that name it.
NAMING = {
    "nodes": ("id",),
    "node_sections": ("node_id",),
    "node_verifications": ("node_id",),
    "node_conditions": ("node_id",),
    "node_findings": ("node_id",),
    "node_notes": ("node_id",),
    "verification_results": ("node_id",),
    "jobs": ("node_id",),
    "leases": ("task_id",),
    "file_locks": ("task_id",),
    "reservations": ("node_id",),
    "node_relations": ("source_id", "target_id"),
    "nodes_fts": ("node_id",),
    "index_state": ("node_id",),
    "vec_nodes": ("node_id",),
}


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def _tm_dir(root: Path) -> Path:
    return root / ".taskmanager"


def _state(root: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(_tm_dir(root) / "state.db")
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    return conn


def _audit(root: Path) -> sqlite3.Connection:
    return sqlite3.connect(_tm_dir(root) / "audit.db")


def _guide_node(root: Path) -> None:
    """Node `guide` as `tm spec add --slug guide` wrote it, with the event it recorded; written
    by hand, since tm now refuses the id."""
    repo = NodeRepository(closed_with_test(DatabaseManager(_tm_dir(root))))
    repo.save_node(Node(id=GUIDE, kind=NodeKind.SPEC, title="Project guide", status=Status.READY))
    with closing(_audit(root)) as audit:
        audit.execute(
            "INSERT INTO ledger_events (actor_id, command, target_id, payload_json) "
            "VALUES ('cli', 'spec_add', ?, '{\"title\": \"Project guide\"}')",
            (GUIDE,),
        )
        audit.commit()


def _lease(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO leases (task_id, agent_id, session_id, branch_name, action, token) "
        "VALUES (?, 'agent-a', 'sess-1', 'tm/guide', 'implement', 'tok')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO file_locks (domain, file_path, task_id, lock_type) "
        "VALUES ('.', 'guide.py', ?, 'exclusive')",
        (GUIDE,),
    )


def _records(conn: sqlite3.Connection) -> None:
    """One row naming the node in each table that holds a node's records."""
    conn.execute(
        "INSERT INTO node_verifications (node_id, verification_type, target_path) "
        "VALUES (?, 'test_command', 'pytest')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO node_conditions (node_id, idx, needs, command) VALUES (?, 0, 'up', 'true')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
        "VALUES (?, 1, 'review', 'minor', 'a.py:1', 'it breaks')",
        (GUIDE,),
    )
    conn.execute("INSERT INTO node_notes (node_id, number, text) VALUES (?, 1, 'a note')", (GUIDE,))
    conn.execute(
        "INSERT INTO verification_results (node_id, row_key, on_own_branch, passed, timed_out, "
        "ran_at, ran_by) VALUES (?, 'row', 1, 1, 0, '2026-12-01 10:00:00', 'cli')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO jobs (id, kind, node_id, repo, target, state, heartbeat) "
        "VALUES ('job-guide', 'merge', ?, 'core', 'main', 'succeeded', '2026-12-01 10:00:00')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO reservations (node_id, session_id, run_id, expires_at) "
        "VALUES (?, 'sess-1', 'run-1', '2026-12-01 10:00:00')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO index_state (node_id, target_type, section_key, content_hash) "
        "VALUES (?, 'section', 'implement', 'h')",
        (GUIDE,),
    )
    conn.execute(
        "INSERT INTO vec_nodes (node_id, target_type, section_key, embedding) "
        "VALUES (?, 'section', 'implement', ?)",
        (GUIDE, sqlite_vec.serialize_float32([0.0] * 384)),
    )
    _lease(conn)


def build(root: Path) -> None:
    _guide_node(root)
    sections = root / "sections"
    sections.mkdir()
    for key, text in (("implement", IMPLEMENT), ("fix", FIX), ("add", VERB)):
        (sections / key).write_text(f"## {key.capitalize()}\n\n{text}", encoding="utf-8")
    ok(root, "section", "set", f"{GUIDE}:implement", "--file", str(sections / "implement"))
    ok(root, "section", "set", f"{GUIDE}:fix", "--file", str(sections / "fix"))
    ok(root, "section", "set", f"{GUIDE}:implement", "--file", str(sections / "implement"))
    ok(root, "section", "remove", f"{GUIDE}:fix")
    ok(root, "section", "set", f"{GUIDE}:fix", "--file", str(sections / "fix"))
    ok(root, "section", "set", f"{GUIDE}:add", "--file", str(sections / "add"))
    ok(root, "plan", "add", "Left under the guide", "--spec", GUIDE, "--slug", "P1")
    ok(
        root,
        *("decision", "add", "Keep the guide?", "--blocks", GUIDE),
        *("--option", "a|Keep|", "--option", "b|Drop|"),
    )
    with closing(_state(root)) as conn:
        _records(conn)
        conn.commit()


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    return copied("state-step-guide-files", build, tmp_path / "estate", prove=False)


def _migrate(root: Path) -> Result:
    with closing(_state(root)) as conn:
        without_step(conn, STEP)
        conn.commit()
    return ok(root, "db", "migrate")


def _ledger(root: Path) -> list[tuple[str, str, dict[str, Any]]]:
    with closing(_audit(root)) as audit:
        rows = audit.execute(
            "SELECT command, target_id, payload_json FROM ledger_events "
            "WHERE target_id = ? OR target_id LIKE ? ORDER BY id",
            (GUIDE, f"{GUIDE}:%"),
        ).fetchall()
    return [(command, target, json.loads(raw)) for command, target, raw in rows]


def _naming(root: Path) -> dict[str, int]:
    """How many rows of each table the database holds name the node."""
    with closing(_state(root)) as conn:
        present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
        return {
            table: conn.execute(
                f"SELECT count(*) FROM {table} WHERE {' OR '.join(f'{c} = ?' for c in cols)}",
                (GUIDE,) * len(cols),
            ).fetchone()[0]
            for table, cols in NAMING.items()
            if table in present
        }


def test_each_guide_section_becomes_its_file_without_its_header_line(root: Path) -> None:
    _migrate(root)

    assert guides.roles(root) == ["fix", "implement", "topic-add"]
    assert guides.read(root, "implement") == IMPLEMENT
    assert guides.read(root, "fix") == FIX
    assert guides.read(root, "topic-add") == VERB
    shown = ok(root, "guide", "implement", "--project").stdout
    assert shown == IMPLEMENT


def test_the_section_history_reads_as_guide_events(root: Path) -> None:
    _migrate(root)

    def event(verb: str, role: str) -> tuple[str, str, dict[str, Any]]:
        return (f"guide_{verb}", f"guide:{role}", {"role": role, "why": "", "text": None})

    assert _ledger(root) == [
        event("add", "implement"),
        event("add", "fix"),
        event("edit", "implement"),
        event("remove", "fix"),
        event("add", "fix"),
        event("add", "topic-add"),
    ]
    history = guides.history(LedgerRepository(closed_with_test(DatabaseManager(_tm_dir(root)))))
    assert [w.verb for w in history["fix"]] == ["add", "remove", "add"]


def test_a_key_mapping_to_a_reserved_word_takes_the_topic_prefix_and_is_printed(
    root: Path,
) -> None:
    out = _migrate(root).stdout

    assert guides.role_for_key("add") == "topic-add"
    assert guides.read(root, "add") is None
    assert guides.read(root, "topic-add") == VERB
    assert "Moved section add of node guide to .taskmanager/guides/topic-add.md" in out
    assert "Moved section implement of node guide to .taskmanager/guides/implement.md" in out


def test_no_row_names_the_guide_node_after_the_step(root: Path) -> None:
    assert all(_naming(root).values()), _naming(root)

    _migrate(root)

    assert not any(_naming(root).values()), _naming(root)
    assert all(target != GUIDE for _, target, _ in _ledger(root))
    assert tm(root, "spec", "get", GUIDE).exit_code == 1


def test_a_child_of_the_guide_node_stands_alone_and_is_named(root: Path) -> None:
    out = _migrate(root).stdout

    assert f"{CHILD} stood under node guide and stands alone now" in out
    plan = json.loads(ok(root, "plan", "get", CHILD, "--json").stdout)
    assert plan["id"] == CHILD
    with closing(_state(root)) as conn:
        parents = conn.execute(
            "SELECT source_id FROM node_relations WHERE target_id = ? AND relation_type = 'contains'",
            (CHILD,),
        ).fetchall()
    assert parents == []


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_the_step_writes_on_state_db_alone_and_leaves_archive_db_untouched(root: Path) -> None:
    archive = _tm_dir(root) / "archive.db"
    with closing(sqlite3.connect(archive)) as conn:
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status) VALUES (?, 'spec', 'Old guide', 'DONE')",
            (GUIDE,),
        )
        conn.execute(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES (?, 'review', 1, '## Review', 'Read the diff.')",
            (GUIDE,),
        )
        conn.commit()
    before = _digest(archive)

    _migrate(root)
    with closing(sqlite3.connect(archive)) as conn:
        next(s for s in state_registry.steps() if s.name == STEP).apply(conn)
        conn.commit()

    assert _digest(archive) == before
    assert guides.roles(root) == ["fix", "implement", "topic-add"]


def test_the_step_never_stops(tmp_path: Path) -> None:
    root = based(tmp_path / "estate")
    _guide_node(root)
    with closing(_state(root)) as conn:
        _lease(conn)
        conn.execute("DROP TABLE index_state")
        conn.commit()
    (_tm_dir(root) / "audit.db").unlink()

    _migrate(root)

    assert guides.roles(root) == []
    assert not any(_naming(root).values()), _naming(root)
    with closing(_state(root)) as conn:
        assert state_registry.applied_through(conn, STEP)


def _section_event(root: Path, command: str, target: str) -> None:
    with closing(_audit(root)) as audit:
        audit.execute(
            "INSERT INTO ledger_events (actor_id, command, target_id, payload_json) "
            "VALUES ('cli', ?, ?, '{}')",
            (command, target),
        )
        audit.commit()


def test_the_section_history_of_a_node_named_guide_in_another_case_stays_its_own(
    root: Path,
) -> None:
    _section_event(root, "section_set", "GUIDE:review")
    _section_event(root, "section_remove", "Guide:review")

    _migrate(root)

    with closing(_audit(root)) as audit:
        rows = audit.execute(
            "SELECT command, target_id, payload_json FROM ledger_events "
            "WHERE target_id IN ('GUIDE:review', 'Guide:review') ORDER BY id"
        ).fetchall()
    assert rows == [
        ("section_set", "GUIDE:review", "{}"),
        ("section_remove", "Guide:review", "{}"),
    ]
    assert guides.roles(root) == ["fix", "implement", "topic-add"]


@pytest.mark.parametrize(("removed", "current"), [("Review", "review"), ("review", "Review")])
def test_a_current_section_takes_its_role_before_a_removed_key_mapping_to_it(
    root: Path, removed: str, current: str
) -> None:
    _section_event(root, "section_set", f"{GUIDE}:{removed}")
    _section_event(root, "section_remove", f"{GUIDE}:{removed}")
    # The node's lease refuses `tm section set`, so the section is written as it would store it.
    with closing(_state(root)) as conn:
        conn.execute(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES (?, ?, 9, '## Review', '\nRead the diff.\n')",
            (GUIDE, current),
        )
        conn.commit()
    _section_event(root, "section_set", f"{GUIDE}:{current}")

    _migrate(root)

    assert guides.read(root, "review") == "Read the diff.\n"
    assert guides.roles(root) == ["fix", "implement", "review", "topic-add"]
    assert _ledger(root)[-3:] == [
        ("guide_add", "guide:review-2", {"role": "review-2", "why": "", "text": None}),
        ("guide_remove", "guide:review-2", {"role": "review-2", "why": "", "text": None}),
        ("guide_add", "guide:review", {"role": "review", "why": "", "text": None}),
    ]


def test_a_section_whose_key_is_its_role_takes_it_before_a_section_mapping_to_it(
    root: Path,
) -> None:
    with closing(_state(root)) as conn:
        conn.executemany(
            "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (GUIDE, "Review", 9, "## Review", "\nRead the plan.\n"),
                (GUIDE, "review", 10, "## Review", "\nRead the diff.\n"),
            ],
        )
        conn.commit()

    _migrate(root)

    assert guides.read(root, "review") == "Read the diff.\n"
    assert guides.read(root, "review-2") == "Read the plan.\n"
