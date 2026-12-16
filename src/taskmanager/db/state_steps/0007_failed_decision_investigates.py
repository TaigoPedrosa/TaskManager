"""Each open failed decision tm raised offering `abandon` and `reopen` offers what tm raises now:
`investigate`, with a custom answer that reopens, under the question tm asks now, in the node and
in its search row. An answered or withdrawn one stays the record of what was offered, and one
whose frontmatter does not parse stays as it is."""

import json
import sqlite3
from typing import Final

from taskmanager.core.failed_decision import failed_question
from taskmanager.db.schema import as_current_failed_decision

KIND: Final = "rewrite"
LEGACY_VERSION: Final = None


def apply(conn: sqlite3.Connection) -> None:
    changed = []
    for node_id, raw in conn.execute(
        "SELECT id, frontmatter_json FROM nodes WHERE kind = 'decision' AND status = 'OPEN'"
    ).fetchall():
        try:
            frontmatter = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if as_current_failed_decision(frontmatter):
            title = failed_question(frontmatter["decision"]["subject"])
            changed.append((title, json.dumps(frontmatter), node_id))
    conn.executemany("UPDATE nodes SET title = ?, frontmatter_json = ? WHERE id = ?", changed)
    conn.executemany(
        "UPDATE nodes_fts SET title = ?, frontmatter_text = ? WHERE node_id = ?", changed
    )
