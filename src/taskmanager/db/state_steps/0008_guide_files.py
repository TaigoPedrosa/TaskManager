"""The project guide is files, no longer the sections of node `guide`: each section is the file
of the role its key maps to, under `.taskmanager/guides`, its section history in `audit.db` reads
as that role's guide events, and the node is gone with every row that names it. A child of the
node stands alone. The files and the ledger beside the database belong to the hot estate, so the
step reads its own file name and leaves any other database sharing the schema, `archive.db`
among them, as it is. It never refuses: a step that stops leaves no tm able to open the estate
it stopped on."""

import contextlib
import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Final

import sqlite_vec  # type: ignore[import-untyped]

from taskmanager.engine.guides import guides_dir, role_for_key, roles_for_keys

KIND: Final = "rewrite"
LEGACY_VERSION: Final = None

NODE: Final = "guide"
_SECTION_COMMANDS: Final = ("section_set", "section_append", "section_remove")

# Every table whose rows name a node, by the columns that name it. `tm db migrate` runs a step
# with foreign keys off, so no row goes with the node unless the step deletes it.
_NAMING: Final = {
    "node_sections": ("node_id",),
    "node_verifications": ("node_id",),
    "node_conditions": ("node_id",),
    "node_findings": ("node_id",),
    "node_notes": ("node_id",),
    "verification_results": ("node_id",),
    "jobs": ("node_id",),
    "file_locks": ("task_id",),
    "leases": ("task_id",),
    "reservations": ("node_id",),
    "node_relations": ("source_id", "target_id"),
    "external_relations": ("source_id", "target_id"),
    "nodes_fts": ("node_id",),
    "index_state": ("node_id",),
    "vec_nodes": ("node_id",),
    "nodes": ("id",),
}


def _state_file(conn: sqlite3.Connection) -> Path | None:
    (_, _, file) = conn.execute("PRAGMA database_list").fetchone()
    return Path(file) if file and Path(file).name == "state.db" else None


def _section_events(audit: Path) -> list[tuple[int, str, str]]:
    """Each section event of the node, as its ledger id, command and section key, oldest first."""
    prefix = f"{NODE}:"
    with contextlib.closing(sqlite3.connect(audit)) as ledger:
        # LIKE folds ASCII case, which would take the history of a node named `GUIDE`.
        rows = ledger.execute(
            "SELECT id, command, target_id FROM ledger_events WHERE substr(target_id, 1, ?) = ? "
            f"AND command IN ({', '.join('?' * len(_SECTION_COMMANDS))}) ORDER BY id",
            (len(prefix), prefix, *_SECTION_COMMANDS),
        ).fetchall()
    return [(row_id, command, target.removeprefix(prefix)) for row_id, command, target in rows]


def _rewrite_history(
    audit: Path, events: list[tuple[int, str, str]], roles: dict[str, str]
) -> None:
    """A set or append is the role's add where it holds no file at that point of the history and
    its edit otherwise; a remove is its remove. The node's own events go."""
    held: set[str] = set()
    rewritten = []
    for row_id, command, key in events:
        role = roles[key]
        if command == "section_remove":
            verb = "remove"
            held.discard(role)
        else:
            verb = "edit" if role in held else "add"
            held.add(role)
        payload = json.dumps({"role": role, "why": "", "text": None})
        rewritten.append((f"guide_{verb}", f"guide:{role}", payload, row_id))
    with contextlib.closing(sqlite3.connect(audit)) as ledger:
        ledger.executemany(
            "UPDATE ledger_events SET command = ?, target_id = ?, payload_json = ? WHERE id = ?",
            rewritten,
        )
        ledger.execute("DELETE FROM ledger_events WHERE target_id = ?", (NODE,))
        ledger.commit()


def _remove_node(conn: sqlite3.Connection) -> None:
    present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
    # vec_nodes is a vec0 table, which a connection reads only with the extension loaded.
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    for table, columns in _NAMING.items():
        if table in present:
            conn.execute(
                f"DELETE FROM {table} WHERE {' OR '.join(f'{c} = ?' for c in columns)}",
                (NODE,) * len(columns),
            )


def _by_claim(current: Iterable[str], past: Iterable[str]) -> list[str]:
    """The keys in the order they claim a role: a current section before a key only the history
    holds, so `tm guide <role>` still prints what it printed, and among each, a key that is its
    own role before one that only maps to it."""
    held = set(current)
    return sorted(
        held | set(past),
        key=lambda key: (key not in held, role_for_key(key) != key, key),
    )


def apply(conn: sqlite3.Connection) -> None:
    state = _state_file(conn)
    if state is None or not conn.execute("SELECT 1 FROM nodes WHERE id = ?", (NODE,)).fetchone():
        return
    sections = dict(
        conn.execute(
            "SELECT section_key, content FROM node_sections WHERE node_id = ? ORDER BY section_key",
            (NODE,),
        ).fetchall()
    )
    audit = state.with_name("audit.db")
    # Connecting to a missing ledger would create it.
    events = _section_events(audit) if audit.exists() else []
    roles = roles_for_keys(_by_claim(sections, {key for _, _, key in events}))
    folder = guides_dir(state.parent.parent)
    for key, content in sections.items():
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{roles[key]}.md").write_text(content.lstrip("\n"), encoding="utf-8")
        print(f"Moved section {key} of node {NODE} to .taskmanager/guides/{roles[key]}.md")
    if audit.exists():
        _rewrite_history(audit, events, roles)
    children = [
        child
        for (child,) in conn.execute(
            "SELECT target_id FROM node_relations WHERE source_id = ? AND relation_type = 'contains' "
            "ORDER BY target_id",
            (NODE,),
        )
    ]
    _remove_node(conn)
    for child in children:
        print(f"{child} stood under node {NODE} and stands alone now")
