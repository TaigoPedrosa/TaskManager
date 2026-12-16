"""A lock row holds its domain, scope and mode: `write` becomes `exclusive` with the whole file
as its scope, in the domain `lock_domain` names for its lease's node and action. Lease rows are
left as they are, so every live claim keeps its token."""

import json
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Final

from taskmanager.core.enums import NodeKind
from taskmanager.core.lockscope import lock_domain
from taskmanager.core.status import Action, DecisionStatus, Merge, Status
from taskmanager.db.state_registry import rebuild_table

if TYPE_CHECKING:
    from taskmanager.engine.stepgraph import Snapshot

KIND: Final = "rebuild"
LEGACY_VERSION: Final = None

BODY_SQL: Final = """
    domain TEXT NOT NULL,
    file_path TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL REFERENCES leases(task_id) ON DELETE CASCADE,
    lock_type TEXT NOT NULL CHECK (lock_type IN ('exclusive', 'shared')),
    PRIMARY KEY (domain, file_path, scope, task_id)
"""


def _estate_root(conn: sqlite3.Connection) -> Path | None:
    """`state.db` and `archive.db` both sit in `<root>/.taskmanager/`; an in-memory database
    has no estate around it."""
    path = next(f for _, name, f in conn.execute("PRAGMA database_list") if name == "main")
    return Path(path).parent.parent if path else None


def _stored_tree(conn: sqlite3.Connection) -> Snapshot:
    """The node tree as the database holds it, each node's top read under the estate's config,
    as a claim's snapshot reads it."""
    # Function-level: the engine imports the db package this step is loaded from.
    from taskmanager.engine.config import ConfigStore, ProjectConfig
    from taskmanager.engine.snapshot import with_tops
    from taskmanager.engine.stepgraph import SnapNode, Snapshot

    parents: dict[str, str] = {}
    for parent, child in conn.execute(
        "SELECT source_id, target_id FROM node_relations WHERE relation_type = 'contains' "
        "ORDER BY rowid"
    ):
        parents.setdefault(child, parent)
    nodes = {}
    for node_id, kind, status, merge, repo, frontmatter in conn.execute(
        "SELECT id, kind, status, merge, target_repo, frontmatter_json FROM nodes"
    ):
        stored = json.loads(frontmatter)
        # The merge words step renames the key, and a database may not hold it yet.
        merge_on = stored.get("merge_on", stored.get("land_on"))
        nodes[node_id] = SnapNode(
            id=node_id,
            kind=NodeKind(kind),
            parent=parents.get(node_id),
            merge=Merge(merge),
            # A database below the merge words step stores the end state as COMPLETED, and code
            # on its target with its review owed as LANDED: each is on its target, as DONE is.
            status=DecisionStatus(status)
            if kind == NodeKind.DECISION
            else Status("DONE" if status in ("COMPLETED", "LANDED") else status),
            repo=repo,
            merge_on=None if merge_on is None else str(merge_on),
        )
    root = _estate_root(conn)
    # The hook rename is written only once every state step has committed.
    stored = ConfigStore(root).read_in_merge_words() if root else {}
    branches = ProjectConfig(repos=stored.get("repos", {}))
    return with_tops(Snapshot(nodes=nodes, edges=[]), branches)


def apply(conn: sqlite3.Connection) -> None:
    tree = _stored_tree(conn)
    domains = [
        (task_id, lock_domain(tree, task_id, Action.FIX if action == "fix" else Action.IMPLEMENT))
        for task_id, action in conn.execute(
            "SELECT DISTINCT f.task_id, l.action FROM file_locks f "
            "JOIN nodes n ON n.id = f.task_id LEFT JOIN leases l ON l.task_id = f.task_id"
        ).fetchall()
    ]
    conn.execute("CREATE TEMP TABLE lock_row_domains (task_id TEXT PRIMARY KEY, domain TEXT)")
    conn.executemany("INSERT INTO lock_row_domains VALUES (?, ?)", domains)
    rebuild_table(
        conn,
        "file_locks",
        BODY_SQL,
        {
            # A row whose node is gone holds nothing in any domain a claim names.
            "domain": "COALESCE((SELECT d.domain FROM temp.lock_row_domains d "
            "WHERE d.task_id = file_locks.task_id), '')",
            "scope": "''",
            "lock_type": "'exclusive'",
        },
    )
    conn.execute("DROP TABLE temp.lock_row_domains")
