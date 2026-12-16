"""Each open stranded decision, and each open wait cycle decision tm raised, offers the options tm
raises now: the stranded one's defer and abandon, and the cycle one's defer, set aside every node
that waits on what they move, in the node and in its search row. Every other decision, and one
whose frontmatter does not parse, stays as it is."""

import json
import sqlite3
from typing import Final

from taskmanager.db.schema import retarget_tm_decision

KIND: Final = "rewrite"
LEGACY_VERSION: Final = None


def apply(conn: sqlite3.Connection) -> None:
    changed = []
    for node_id, raw in conn.execute(
        "SELECT id, frontmatter_json FROM nodes WHERE kind = 'decision'"
    ).fetchall():
        try:
            frontmatter = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if retarget_tm_decision(node_id, frontmatter):
            changed.append((json.dumps(frontmatter), node_id))
    conn.executemany("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", changed)
    conn.executemany("UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", changed)
