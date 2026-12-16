"""A path in `declared_files`, `shared_files` and a file verification is written once: `./a.py`,
`a//b.py` and `a/./b.py` become `a.py`, `a/b.py` and `a/b.py`, so the lock grammar, which refuses
those segments, reads every stored path. A verification's results follow its row to the key the
plain path hashes to, so a row proved before the step stays proved."""

import json
import sqlite3
from typing import Any, Final

from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification

KIND: Final = "rewrite"
LEGACY_VERSION: Final = None

_LISTS: Final = ("declared_files", "shared_files")
_PATH_TYPES: Final = ("file_exists", "file_absent", "file_contains")


def _scope_start(text: str) -> int:
    """Where a `::` or `#` scope begins, or the text's length."""
    cuts = [i for i in (text.find("::"), text.find("#")) if i >= 0]
    return min(cuts) if cuts else len(text)


def normal_path(text: str) -> str:
    """`text` without its empty and `.` path segments; the scope after the path is kept."""
    cut = _scope_start(text)
    head, tail = text[:cut], text[cut:]
    kept = [seg for seg in head.split("/") if seg not in ("", ".")]
    if not kept:
        return text
    return "/".join(kept) + ("/" if head.endswith("/") and not tail else "") + tail


def rewritten(frontmatter: dict[str, Any]) -> dict[str, Any] | None:
    """`frontmatter` with each stored key's path normal; None when it already is."""
    changed = False
    after = dict(frontmatter)
    for name in _LISTS:
        items = frontmatter.get(name)
        if not isinstance(items, list):
            continue
        fixed = [normal_path(i) if isinstance(i, str) else i for i in items]
        if fixed != items:
            after[name] = fixed
            changed = True
    return after if changed else None


def apply(conn: sqlite3.Connection) -> None:
    changed = [
        (json.dumps(after), node_id)
        for node_id, raw in conn.execute("SELECT id, frontmatter_json FROM nodes").fetchall()
        if (after := rewritten(json.loads(raw or "{}"))) is not None
    ]
    conn.executemany("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", changed)
    conn.executemany("UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", changed)
    marks = ", ".join("?" * len(_PATH_TYPES))
    for row_id, node_id, kind, path, pattern, query in conn.execute(
        "SELECT id, node_id, verification_type, target_path, expected_pattern, "
        f"codegraph_query_json FROM node_verifications WHERE verification_type IN ({marks})",
        _PATH_TYPES,
    ).fetchall():
        fixed = normal_path(path)
        if fixed == path:
            continue
        stored = NodeVerification(
            node_id=node_id,
            verification_type=VerificationType(kind),
            target_path=path,
            expected_pattern=pattern,
            codegraph_query_json=query,
        )
        plain = stored.model_copy(update={"target_path": fixed})
        conn.execute(
            "UPDATE verification_results SET row_key = ? WHERE node_id = ? AND row_key = ?",
            (plain.row_key, node_id, stored.row_key),
        )
        # Two rows that name one file keep the one already written plainly.
        taken = conn.execute(
            "SELECT 1 FROM node_verifications WHERE node_id = ? AND verification_type = ? "
            "AND target_path = ? AND COALESCE(expected_pattern, '') = COALESCE(?, '')",
            (node_id, kind, fixed, pattern),
        ).fetchone()
        if taken:
            conn.execute("DELETE FROM node_verifications WHERE id = ?", (row_id,))
        else:
            conn.execute(
                "UPDATE node_verifications SET target_path = ? WHERE id = ?", (fixed, row_id)
            )
