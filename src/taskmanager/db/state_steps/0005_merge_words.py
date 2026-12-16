"""The merge vocabulary of what a database stores, whose one step every rename of this change
extends: a node's end state is `DONE`, where it was `COMPLETED`, in the nodes and in every ledger
row, and a landing job is a `merge` job whose steps and recorded phases say `merge-ref`, `checks`
and `merge`, and a condition's stage and a finding's source are `merge`, where they were
`landing`, and a container's repository order is the column `merge_order` and a spec's branch the
frontmatter key `merge_on`, and each unit of a sync job says whether it runs the `parent` gate,
which every unit stored before did, and a node in a review says whether its claim counted it as a
round, and an approved container holds the merge commits of the syncs an agent resolved since,
which no node stored before holds. A node whose code is on its target with a review or fix still
owed is `DONE`, its lease released, with what it owes written on its `:merge`, where `tm db migrate`
reads it to raise the owner's decision, and its move in the ledger; no node then stands at, was
claimed from or resumes at `LANDED`, which the `nodes` table no longer takes. A plan or spec whose
merge, claimed before its first review, has not finished goes back to where that merge was
claimed from, its merge jobs ended, so its review runs on its branch before it merges; code that
merge already put on a target is written as an owed review."""

import json
import sqlite3
from pathlib import Path
from typing import Final

from taskmanager.db.schema import (
    FINDING_AT_RENAMES,
    MERGE_FINDING_SOURCES,
    job_step_case,
    merge_words_in_ledger,
    owed_as_done,
    phases_in_merge_words,
    record_owed_moves,
    unreviewed_merges_rewound,
)
from taskmanager.db.state_registry import rebuild_table, run_script

KIND: Final = "rebuild"
LEGACY_VERSION: Final = None

BODY_SQL: Final = """
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'READY',
    priority INTEGER NOT NULL DEFAULT 50,
    ordinal INTEGER NOT NULL DEFAULT 0,
    target_repo TEXT,
    acceptable_models TEXT NOT NULL DEFAULT '[]',
    frontmatter_json TEXT NOT NULL DEFAULT '{}',
    claimed_from TEXT CHECK (
        claimed_from IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED', 'FAILED')
    ),
    review INTEGER NOT NULL DEFAULT 1 CHECK (review IN (0, 1)),
    fix INTEGER NOT NULL DEFAULT 1 CHECK (fix IN (0, 1)),
    merge TEXT NOT NULL DEFAULT 'spec' CHECK (merge IN ('parent', 'spec')),
    outcome TEXT CHECK (outcome IN ('approve', 'reject', 'merge_failed')),
    verdict TEXT,
    fix_for TEXT CHECK (fix_for IN ('approve', 'reject', 'merge_failed')),
    review_cycles INTEGER NOT NULL DEFAULT 0 CHECK (review_cycles >= 0),
    merge_attempts INTEGER NOT NULL DEFAULT 0 CHECK (merge_attempts >= 0),
    step_failures INTEGER NOT NULL DEFAULT 0 CHECK (step_failures >= 0),
    branch TEXT,
    requires TEXT NOT NULL DEFAULT '[]',
    merge_order TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, rev INTEGER NOT NULL DEFAULT 0, on_target INTEGER NOT NULL DEFAULT 0 CHECK (on_target IN (0, 1)),
    investigations INTEGER NOT NULL DEFAULT 0 CHECK (investigations >= 0),
    resume_at TEXT CHECK (resume_at IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED')), fix_disputed INTEGER NOT NULL DEFAULT 0 CHECK (fix_disputed IN (0, 1)),
    review_counted INTEGER NOT NULL DEFAULT 0 CHECK (review_counted IN (0, 1)),
    resync_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(resync_json)),
    CHECK ((status = 'INVESTIGATING') = (claimed_from IS 'FAILED')),
    CHECK (fix <= review),
    CHECK ((kind = 'decision' AND status IN ('OPEN', 'ANSWERED', 'WITHDRAWN')) OR (kind <> 'decision' AND status IN ('READY', 'IMPLEMENTING', 'IMPLEMENTED', 'REVIEWING', 'REVIEWED', 'FIXING', 'FIXED', 'MERGING', 'INVESTIGATING', 'DONE', 'FAILED', 'DEFERRED', 'ABANDONED', 'SUPERSEDED')))
"""

# `nodes` while the step moves each node still owing a step on merged code to DONE.
_OWING_BODY_SQL: Final = (
    BODY_SQL.replace("'FIXED', 'FAILED')", "'FIXED', 'LANDED', 'FAILED')")
    .replace("'FIXED'))", "'FIXED', 'LANDED'))")
    .replace("'INVESTIGATING', 'DONE'", "'INVESTIGATING', 'LANDED', 'DONE'")
)

JOBS_BODY_SQL: Final = """
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('merge', 'sync', 'command')),
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'needs_agent', 'succeeded', 'own_defect', 'condition_unmet', 'expired', 'failed')),
    step TEXT,
    worktree TEXT,
    pid INTEGER,
    heartbeat TIMESTAMP NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}',
    started_at TIMESTAMP,
    ended_at TIMESTAMP,
    phases_json TEXT NOT NULL DEFAULT '[]'
"""
JOBS_INDEX_SQL: Final = "CREATE INDEX IF NOT EXISTS idx_jobs_node ON jobs(node_id)"

# Dropping `nodes` drops the trigger that names it, so the rebuild puts it back.
NODES_REV_TRIGGER_SQL: Final = """
CREATE TRIGGER IF NOT EXISTS trg_nodes_rev
AFTER UPDATE ON nodes
WHEN NEW.rev = OLD.rev
BEGIN
    UPDATE nodes SET rev = OLD.rev + 1 WHERE id = NEW.id;
END;
"""


CONDITIONS_BODY_SQL: Final = """
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    needs TEXT NOT NULL,
    command TEXT NOT NULL CHECK (trim(command) <> ''),
    stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'merge')),
    PRIMARY KEY (node_id, idx)
"""

FINDINGS_BODY_SQL: Final = f"""
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    source TEXT NOT NULL CHECK (source IN ({MERGE_FINDING_SOURCES})),
    severity TEXT NOT NULL CHECK (severity IN ('blocking', 'minor')),
    at TEXT NOT NULL CHECK (trim(at) <> ''),
    breaks TEXT NOT NULL CHECK (trim(breaks) <> ''),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed', 'disputed')),
    answer TEXT, tip TEXT, ruling TEXT CHECK (ruling IN ('upheld', 'dismissed', 'minor')), ruled_by TEXT,
    PRIMARY KEY (node_id, number)
"""

RELATIONS_BODY_SQL: Final = """
    source_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'merge')),
    PRIMARY KEY (source_id, target_id, relation_type)
"""

EXTERNAL_RELATIONS_BODY_SQL: Final = """
    source_id TEXT NOT NULL,
    target_id TEXT NOT NULL,
    relation_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'merge')),
    PRIMARY KEY (source_id, target_id, relation_type)
"""

# Dropping a table drops the triggers that name it, so each rebuild puts them back.
NODE_KEYED_TRIGGERS_SQL: Final = """
CREATE TRIGGER IF NOT EXISTS trg_{table}_rev_ins
AFTER INSERT ON {table}
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;
CREATE TRIGGER IF NOT EXISTS trg_{table}_rev_upd
AFTER UPDATE ON {table}
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;
CREATE TRIGGER IF NOT EXISTS trg_{table}_rev_del
AFTER DELETE ON {table}
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;
"""

RELATIONS_TRIGGERS_SQL: Final = """
CREATE TRIGGER IF NOT EXISTS trg_node_relations_rev_ins
AFTER INSERT ON node_relations
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (NEW.source_id, NEW.target_id);
END;
CREATE TRIGGER IF NOT EXISTS trg_node_relations_rev_upd
AFTER UPDATE ON node_relations
BEGIN
    UPDATE nodes SET rev = rev + 1
    WHERE id IN (OLD.source_id, OLD.target_id, NEW.source_id, NEW.target_id);
END;
CREATE TRIGGER IF NOT EXISTS trg_node_relations_rev_del
AFTER DELETE ON node_relations
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.source_id, OLD.target_id);
END;
"""

# A review in hand counted as a round when it was claimed from IMPLEMENTED, or from a fix that
# answered a rejection: what the claim wrote before it stored the answer.
_REVIEW_COUNTED: Final = (
    "CASE WHEN status = 'REVIEWING' AND (claimed_from = 'IMPLEMENTED' "
    "OR (claimed_from = 'FIXED' AND fix_for = 'reject')) THEN 1 ELSE 0 END"
)

_STAGE_AS_MERGE: Final = {"stage": "CASE stage WHEN 'landing' THEN 'merge' ELSE stage END"}
_SOURCE_AS_MERGE: Final = {
    "source": "CASE source WHEN 'landing' THEN 'merge' ELSE source END",
    "at": "CASE WHEN source = 'landing' THEN CASE at "
    + " ".join(f"WHEN '{old}' THEN '{new}'" for old, new in FINDING_AT_RENAMES.items())
    + " ELSE at END ELSE at END",
}


def _holds(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone()
        is not None
    )


def _rewrite_stages(conn: sqlite3.Connection) -> None:
    """The condition stage, and the finding source and the `at` a merge job wrote on its own
    findings, `landing`, are `merge`."""
    rebuild_table(conn, "node_conditions", CONDITIONS_BODY_SQL, _STAGE_AS_MERGE)
    run_script(conn, NODE_KEYED_TRIGGERS_SQL.format(table="node_conditions"))
    rebuild_table(conn, "node_findings", FINDINGS_BODY_SQL, _SOURCE_AS_MERGE)
    run_script(conn, NODE_KEYED_TRIGGERS_SQL.format(table="node_findings"))
    rebuild_table(conn, "node_relations", RELATIONS_BODY_SQL, _STAGE_AS_MERGE)
    run_script(conn, RELATIONS_TRIGGERS_SQL)
    if _holds(conn, "external_relations"):
        rebuild_table(conn, "external_relations", EXTERNAL_RELATIONS_BODY_SQL, _STAGE_AS_MERGE)


def _holds_ledger(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ledger_events'"
        ).fetchone()
        is not None
    )


def _rewrite_ledger(conn: sqlite3.Connection) -> None:
    if _holds_ledger(conn):
        merge_words_in_ledger(conn)


def _sibling_audit(conn: sqlite3.Connection) -> Path | None:
    """The ledger database beside the one `conn` migrates, which `tm db migrate` reaches only
    through the state database's steps."""
    (_, _, file) = conn.execute("PRAGMA database_list").fetchone()
    audit = Path(file).with_name("audit.db") if file else None
    return audit if audit is not None and audit.exists() else None


def _rewrite_jobs(conn: sqlite3.Connection) -> None:
    rebuild_table(
        conn,
        "jobs",
        JOBS_BODY_SQL,
        {"kind": "CASE kind WHEN 'land' THEN 'merge' ELSE kind END", "step": job_step_case()},
    )
    conn.execute(JOBS_INDEX_SQL)
    rows = conn.execute(
        "SELECT id, phases_json FROM jobs WHERE kind = 'merge' AND phases_json <> '[]'"
    ).fetchall()
    conn.executemany(
        "UPDATE jobs SET phases_json = ? WHERE id = ?",
        [(phases_in_merge_words(raw), job_id) for job_id, raw in rows],
    )
    _gated_sync_units(conn)


def _gated_sync_units(conn: sqlite3.Connection) -> None:
    """Each `(source, branch, repository)` unit of a sync job gains `gate` true."""
    rewritten = []
    for job_id, raw in conn.execute(
        "SELECT id, result_json FROM jobs "
        "WHERE kind = 'sync' AND json_type(result_json, '$.units') = 'array'"
    ):
        result = json.loads(raw)
        result["units"] = [[*unit, True] for unit in result["units"]]
        rewritten.append((json.dumps(result), job_id))
    conn.executemany("UPDATE jobs SET result_json = ? WHERE id = ?", rewritten)


def _rewrite_frontmatter(conn: sqlite3.Connection) -> None:
    """A spec's frontmatter key `land_on` is `merge_on`, in the node and in its search row."""
    for node_id, raw in conn.execute(
        "SELECT id, frontmatter_json FROM nodes WHERE frontmatter_json LIKE '%land_on%'"
    ).fetchall():
        frontmatter = json.loads(raw)
        # Rebuilt key by key, so the key keeps its place among the others.
        renamed = json.dumps(
            {("merge_on" if k == "land_on" else k): v for k, v in frontmatter.items()}
        )
        conn.execute("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", (renamed, node_id))
        conn.execute(
            "UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", (renamed, node_id)
        )


def apply(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE nodes RENAME COLUMN land_order TO merge_order")
    _rewrite_ledger(conn)
    audit = _sibling_audit(conn)
    ledger = sqlite3.connect(audit) if audit is not None else None
    try:
        if ledger is not None:
            _rewrite_ledger(ledger)
            ledger.commit()
        rebuild_table(
            conn,
            "nodes",
            _OWING_BODY_SQL,
            {
                "status": "CASE status WHEN 'COMPLETED' THEN 'DONE' ELSE status END",
                "review_counted": _REVIEW_COUNTED,
            },
        )
        # Before the revision trigger returns: a renamed key changes no node a reader holds.
        _rewrite_frontmatter(conn)
        conn.execute(NODES_REV_TRIGGER_SQL)
        # After the revision trigger returns: a reader holding an owed node sees it move.
        moved = owed_as_done(conn) + unreviewed_merges_rewound(conn)
        # archive.db holds its own ledger.
        if _holds_ledger(conn):
            record_owed_moves(conn, moved)
        elif ledger is not None:
            record_owed_moves(ledger, moved)
            ledger.commit()
    finally:
        if ledger is not None:
            ledger.close()
    # Every node that stood at LANDED, or was claimed from it or resumes at it, is DONE now.
    rebuild_table(conn, "nodes", BODY_SQL)
    conn.execute(NODES_REV_TRIGGER_SQL)
    _rewrite_jobs(conn)
    _rewrite_stages(conn)
