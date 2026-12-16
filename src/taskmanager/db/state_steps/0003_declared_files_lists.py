"""`declared_files` is a list of lock keys: a stored string becomes a one-item list, and paths
under `files` move into `declared_files`, after any it already lists."""

import json
import sqlite3
from typing import Any, Final

KIND: Final = "rewrite"
LEGACY_VERSION: Final = None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def rewritten(frontmatter: dict[str, Any]) -> dict[str, Any] | None:
    """`frontmatter` with `declared_files` as a list and no `files`; None when it already is."""
    declared = frontmatter.get("declared_files")
    if "files" not in frontmatter and (declared is None or isinstance(declared, list)):
        return None
    moved = {k: v for k, v in frontmatter.items() if k != "files"}
    keys: list[Any] = []
    for key in [*_as_list(declared), *_as_list(frontmatter.get("files"))]:
        # A stored item may be any JSON value, so equality, not hashing, drops the repeats.
        if key not in keys:
            keys.append(key)
    moved["declared_files"] = keys
    return moved


def apply(conn: sqlite3.Connection) -> None:
    changed = [
        (json.dumps(after), node_id)
        for node_id, raw in conn.execute("SELECT id, frontmatter_json FROM nodes").fetchall()
        if (after := rewritten(json.loads(raw or "{}"))) is not None
    ]
    conn.executemany("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", changed)
    conn.executemany("UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", changed)
