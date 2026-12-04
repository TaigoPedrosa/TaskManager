import json
import re
import sqlite3
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Final

from taskmanager.core.status import (
    CheckResult,
    DecisionStatus,
    FindingSource,
    FindingState,
    Severity,
    Status,
)
from taskmanager.db.strip import Rewrite, migration_12

# audit.db and cache.db: neither has moved past its first shape yet.
SCHEMA_VERSION = 1

# state.db: bumped and migrated separately, since it changes far more often than the ledger
# or the cache.
STATE_SCHEMA_VERSION = 12


def _values(enum: type[StrEnum]) -> str:
    return ", ".join(f"'{member.value}'" for member in enum)


def _status_check(cycle_statuses: str) -> str:
    return (
        f"CHECK ((kind = 'decision' AND status IN ({_values(DecisionStatus)})) "
        f"OR (kind <> 'decision' AND status IN ({cycle_statuses})))"
    )


# Built from the enums so the vocabulary SQLite enforces and the one the code writes cannot drift.
NODE_STATUS_CHECK = _status_check(_values(Status))
# Schemas 3 to 10 stored the statuses before INVESTIGATING.
_NODE_STATUS_CHECK_V10 = _status_check(
    ", ".join(f"'{s.value}'" for s in Status if s is not Status.INVESTIGATING)
)

# `ALTER TABLE ... ADD COLUMN` writes a new column's text straight after the last column's, so
# the fresh `nodes` below carries it there too and both store the same `sqlite_master.sql`.
_ON_TARGET_COLUMN = "on_target INTEGER NOT NULL DEFAULT 0 CHECK (on_target IN (0, 1))"

# A failed node is claimed from FAILED into an investigation, which resumes it at a stable status.
_INVESTIGATION_COLUMNS = """\
    investigations INTEGER NOT NULL DEFAULT 0 CHECK (investigations >= 0),
    resume_at TEXT CHECK (resume_at IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED', 'LANDED')),
    CHECK ((status = 'INVESTIGATING') = (claimed_from IS 'FAILED')),"""
_CLAIMED_FROM_CHECK = "claimed_from IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED', 'LANDED'"

_NODES_BODY_SQL = (
    """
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
        """
    + _CLAIMED_FROM_CHECK
    + """, 'FAILED')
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
    land_order TEXT NOT NULL DEFAULT '[]',
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, rev INTEGER NOT NULL DEFAULT 0, """
    + _ON_TARGET_COLUMN
    + """,
"""
    + _INVESTIGATION_COLUMNS
    + """
    CHECK (fix <= review),
    """
    + NODE_STATUS_CHECK
    + "\n)"
)

_LEASES_BODY_SQL = """
    task_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    account_id TEXT,
    worktree_path TEXT,
    branch_name TEXT NOT NULL,
    acquired_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    last_heartbeat TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    ttl_seconds INTEGER DEFAULT 300 CHECK (ttl_seconds IS NULL OR ttl_seconds > 0),
    action TEXT CHECK (action IN ('implement', 'review', 'fix', 'merge', 'sync', 'investigate')),
    review_hash TEXT,
    model TEXT,
    token TEXT NOT NULL
)"""

# Shared by the fresh schema and the migration that adds it, so both store the same text. Its
# `rev` triggers live here, not with the others: those are replayed by migrations older than it.
_FINDINGS_SQL = f"""CREATE TABLE IF NOT EXISTS node_findings (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    source TEXT NOT NULL CHECK (source IN ({_values(FindingSource)})),
    severity TEXT NOT NULL CHECK (severity IN ({_values(Severity)})),
    at TEXT NOT NULL CHECK (trim(at) <> ''),
    breaks TEXT NOT NULL CHECK (trim(breaks) <> ''),
    rule TEXT,
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ({_values(FindingState)})),
    answer TEXT,
    PRIMARY KEY (node_id, number)
);

CREATE TRIGGER IF NOT EXISTS trg_node_findings_rev_ins
AFTER INSERT ON node_findings
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_findings_rev_upd
AFTER UPDATE ON node_findings
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_findings_rev_del
AFTER DELETE ON node_findings
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;
"""

# An implement or fix step's report as records: each deletion its red-check ran, and one-line
# notes. Schema 7 wrote the checks table below; schema 8 rebuilds it to take `waived`.
_CHECKS_TABLE_SQL_V7 = """CREATE TABLE IF NOT EXISTS node_checks (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    deleted TEXT NOT NULL CHECK (trim(deleted) <> ''),
    result TEXT NOT NULL CHECK (result IN ('red', 'green')),
    test TEXT CHECK ((result = 'red') = (test IS NOT NULL AND trim(test) <> '')),
    PRIMARY KEY (node_id, number)
);
"""

# A red check names the test that failed, a waived one why no test can; a green one names none.
_CHECKS_BODY_SQL = f"""
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    deleted TEXT NOT NULL CHECK (trim(deleted) <> ''),
    result TEXT NOT NULL CHECK (result IN ({_values(CheckResult)})),
    test TEXT CHECK ((result = 'green') = (test IS NULL OR trim(test) = '')),
    PRIMARY KEY (node_id, number)
)"""

_CHECKS_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_node_checks_rev_ins
AFTER INSERT ON node_checks
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_checks_rev_upd
AFTER UPDATE ON node_checks
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_checks_rev_del
AFTER DELETE ON node_checks
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;
"""

_NOTES_SQL = """
CREATE TABLE IF NOT EXISTS node_notes (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    text TEXT NOT NULL CHECK (trim(text) <> ''),
    PRIMARY KEY (node_id, number)
);

CREATE TRIGGER IF NOT EXISTS trg_node_notes_rev_ins
AFTER INSERT ON node_notes
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_notes_rev_upd
AFTER UPDATE ON node_notes
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_notes_rev_del
AFTER DELETE ON node_notes
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;
"""

# A discovery's hold on a node it chose, until the claim or `expires_at`: beside the leases, so one
# transaction reads both before choosing.
_RESERVATIONS_SQL = """
CREATE TABLE IF NOT EXISTS reservations (
    node_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
"""

# Quoted because `ALTER TABLE ... RENAME TO` writes the new name quoted, so a fresh estate and
# one the migrations below rebuilt store byte-identical `sqlite_master.sql` for `nodes` and
# `node_checks`.
STATE_SCHEMA_SQL = (
    '\nCREATE TABLE IF NOT EXISTS "nodes" ('
    + _NODES_BODY_SQL
    + """;

CREATE TABLE IF NOT EXISTS node_sections (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    section_key TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    header TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY (node_id, section_key)
);

CREATE TABLE IF NOT EXISTS node_relations (
    source_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    target_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    relation_type TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (source_id, target_id, relation_type)
);

CREATE TABLE IF NOT EXISTS node_verifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    verification_type TEXT NOT NULL,
    target_path TEXT NOT NULL,
    expected_pattern TEXT,
    codegraph_query_json TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_node_verifications ON node_verifications (
    node_id, verification_type, target_path, COALESCE(expected_pattern, '')
);

CREATE TABLE IF NOT EXISTS node_conditions (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    idx INTEGER NOT NULL,
    needs TEXT NOT NULL,
    command TEXT NOT NULL CHECK (trim(command) <> ''),
    stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'landing')),
    PRIMARY KEY (node_id, idx)
);

CREATE VIRTUAL TABLE IF NOT EXISTS nodes_fts USING fts5(
    node_id UNINDEXED,
    title,
    frontmatter_text,
    content_text,
    tokenize='porter unicode61'
);

CREATE TABLE IF NOT EXISTS embedding_metadata (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    provider TEXT NOT NULL,
    model_name TEXT NOT NULL,
    dimensions INTEGER NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

-- One row per embedded (node, target, section): the hash of the text its vectors were made from.
CREATE TABLE IF NOT EXISTS index_state (
    node_id TEXT NOT NULL,
    target_type TEXT NOT NULL,
    section_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    PRIMARY KEY (node_id, target_type, section_key)
);

-- Leases live beside the nodes so a claim checks and writes both in one transaction.
CREATE TABLE IF NOT EXISTS "leases" ("""
    + _LEASES_BODY_SQL
    + """;

CREATE TABLE IF NOT EXISTS file_locks (
    file_path TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES leases(task_id) ON DELETE CASCADE,
    lock_type TEXT NOT NULL DEFAULT 'write'
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('land', 'sync')),
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN (
            'running', 'needs_agent', 'succeeded', 'own_defect', 'condition_unmet', 'expired'
        )
    ),
    step TEXT,
    worktree TEXT,
    pid INTEGER,
    heartbeat TIMESTAMP NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_jobs_node ON jobs(node_id);

CREATE TABLE IF NOT EXISTS branch_locks (
    repo TEXT NOT NULL,
    branch TEXT NOT NULL,
    holder TEXT NOT NULL,
    heartbeat TIMESTAMP NOT NULL,
    PRIMARY KEY (repo, branch)
);
"""
    + "\n"
    + _FINDINGS_SQL
    + '\nCREATE TABLE IF NOT EXISTS "node_checks" ('
    + _CHECKS_BODY_SQL
    + ";\n"
    + _CHECKS_TRIGGERS_SQL
    + _NOTES_SQL
    + _RESERVATIONS_SQL
)

# One node's `rev` moves on any change to the node itself or to a section, verification,
# condition or relation naming it. Shared by the fresh schema and the migration below so the
# two write sets can never drift apart.
NODE_REV_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS trg_nodes_rev
AFTER UPDATE ON nodes
WHEN NEW.rev = OLD.rev
BEGIN
    UPDATE nodes SET rev = OLD.rev + 1 WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_sections_rev_ins
AFTER INSERT ON node_sections
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_sections_rev_upd
AFTER UPDATE ON node_sections
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_sections_rev_del
AFTER DELETE ON node_sections
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_verifications_rev_ins
AFTER INSERT ON node_verifications
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_verifications_rev_upd
AFTER UPDATE ON node_verifications
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_verifications_rev_del
AFTER DELETE ON node_verifications
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_conditions_rev_ins
AFTER INSERT ON node_conditions
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_node_conditions_rev_upd
AFTER UPDATE ON node_conditions
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id IN (OLD.node_id, NEW.node_id);
END;

CREATE TRIGGER IF NOT EXISTS trg_node_conditions_rev_del
AFTER DELETE ON node_conditions
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;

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

# Applied in order to an estate below STATE_SCHEMA_VERSION, each key the version it produces: a
# script, or a rewrite run on the migrating connection where the change needs Python, which may
# return a `Rewrite`: one line per stored value it changed, and the wrappers it took out.
#
# Schemas 3 and 4 rebuild `nodes`, the way SQLite changes a CHECK. `rowid` is copied because
# `nodes_fts` rows are keyed by it. `legacy_alter_table` stops the rename from re-parsing the
# other tables' triggers, which name `nodes` while it is briefly gone. Dropping `nodes` drops
# its own trigger, which the trigger script then recreates. The connection runs this with
# foreign keys off: under them the drop would cascade into every child table.
_NODE_COLUMNS_V2 = (
    "rowid, id, kind, title, status, priority, ordinal, target_repo, acceptable_models, "
    "frontmatter_json, claimed_from, review, fix, merge, outcome, verdict, fix_for, "
    "review_cycles, merge_attempts, step_failures, branch, requires, land_order, created_at, "
    "updated_at, rev"
)


def _rebuild_nodes(body: str, select: str) -> str:
    return (
        "PRAGMA legacy_alter_table = ON;\n"
        + f"CREATE TABLE nodes_new ({body};\n"
        + f"INSERT INTO nodes_new ({_NODE_COLUMNS_V2}) SELECT {select} FROM nodes;\n"
        + "DROP TABLE nodes;\n"
        + "ALTER TABLE nodes_new RENAME TO nodes;\n"
        + "PRAGMA legacy_alter_table = OFF;\n"
        + NODE_REV_TRIGGERS_SQL
    )


# Schema 11 takes INVESTIGATING, a claim from FAILED and the investigation's two columns; schema
# 10 stored none of them.
_NODES_BODY_SQL_V10 = (
    _NODES_BODY_SQL.replace(_INVESTIGATION_COLUMNS + "\n", "")
    .replace(_CLAIMED_FROM_CHECK + ", 'FAILED')", _CLAIMED_FROM_CHECK + ")")
    .replace(NODE_STATUS_CHECK, _NODE_STATUS_CHECK_V10)
)
_NODE_COLUMNS_V10 = _NODE_COLUMNS_V2 + ", on_target"
_LEASE_COLUMNS = (
    "task_id, agent_id, session_id, account_id, worktree_path, branch_name, acquired_at, "
    "last_heartbeat, ttl_seconds, action, review_hash, model, token"
)
# Each failure of a node the owner already answered counts as one investigation spent, so a node
# reopened as often as `max_investigations` allows goes to the owner on its next failure. Set in
# the copy, not by an UPDATE after it, so no row's `rev` moves.
_ANSWERED_FAILURES = (
    "(SELECT COUNT(*) FROM nodes AS d WHERE d.status = 'ANSWERED' "
    "AND json_extract(d.frontmatter_json, '$.decision.subject') = nodes.id "
    "AND d.title = nodes.id || ' failed: abandon, or investigate?')"
)
_MIGRATION_11 = (
    "PRAGMA legacy_alter_table = ON;\n"
    + f"CREATE TABLE nodes_new ({_NODES_BODY_SQL};\n"
    + f"INSERT INTO nodes_new ({_NODE_COLUMNS_V10}, investigations) "
    + f"SELECT {_NODE_COLUMNS_V10}, {_ANSWERED_FAILURES} FROM nodes;\n"
    + "DROP TABLE nodes;\n"
    + "ALTER TABLE nodes_new RENAME TO nodes;\n"
    + f"CREATE TABLE leases_new ({_LEASES_BODY_SQL};\n"
    + f"INSERT INTO leases_new ({_LEASE_COLUMNS}) SELECT {_LEASE_COLUMNS} FROM leases;\n"
    + "DROP TABLE leases;\n"
    + "ALTER TABLE leases_new RENAME TO leases;\n"
    + "PRAGMA legacy_alter_table = OFF;\n"
    + NODE_REV_TRIGGERS_SQL
)

# Schema 3 takes the current `Status` with the merge column it stored then, `parent` or `main`.
# Schema 4 takes the current merge column, so every row schema 3 held on `main` reads `spec`.
# Schema 5 adds `on_target`, set for a node landed or completed, or one whose review was claimed
# from LANDED. A container's review is claimed only from LANDED or FIXED and a rejected review of
# a fix fails it, so a plan or spec whose review rejected, or whose fix answers that rejection, is
# past its landing; a succeeded `land` job tells it from one a reset put there. A rollup moving
# a container back keeps its outcome and fix_for, so a merge_failed outcome or a merge claimed
# from IMPLEMENTED can come before a landing as well as after one: those start unset, and the
# node's next landing sets it.
_NODES_BODY_SQL_V4 = _NODES_BODY_SQL_V10.replace(f" {_ON_TARGET_COLUMN},", "")
_NODES_BODY_SQL_V3 = _NODES_BODY_SQL_V4.replace(
    "DEFAULT 'spec' CHECK (merge IN ('parent', 'spec'))",
    "DEFAULT 'main' CHECK (merge IN ('parent', 'main'))",
)
# Spelled out rather than read from the tiers' owner: schema 10 stays what it meant when a tier
# is later renamed or added.
_CLAUDE_ID: Final = re.compile(r"claude-(haiku|sonnet|opus|fable)-")
_CLAUDE_FAMILY_TIERS: Final = {
    "haiku": "light",
    "sonnet": "standard",
    "opus": "strong",
    "fable": "strong",
}


def _tier_of(ref: str) -> str:
    match = _CLAUDE_ID.match(ref)
    return _CLAUDE_FAMILY_TIERS[match[1]] if match else ref


def claude_ids_as_tiers(refs: list[str]) -> list[str]:
    """Each Claude family id as its tier, each repeat after the first dropped; any other ref as
    it is."""
    return list(dict.fromkeys(_tier_of(ref) for ref in refs))


def node_models_as_tiers(
    models: list[str], frontmatter: dict[str, Any]
) -> tuple[list[str], dict[str, Any]]:
    """A node's `acceptable_models` and frontmatter with the Claude ids in them, its
    `review_models` included, as tiers."""
    reviewers = frontmatter.get("review_models")
    if isinstance(reviewers, list):
        # As routing reads them.
        reviewers = claude_ids_as_tiers([str(m) for m in reviewers])
        frontmatter = {**frontmatter, "review_models": reviewers}
    return claude_ids_as_tiers(models), frontmatter


def claude_ids_as_tiers_in_nodes(conn: sqlite3.Connection, among: str = "nodes") -> None:
    """`node_models_as_tiers` over each node `among` names, an SQL row source holding `nodes`'
    columns (by default every node)."""
    rows = conn.execute(f"SELECT id, acceptable_models, frontmatter_json FROM {among}").fetchall()
    for node_id, stored_models, stored_frontmatter in rows:
        models = json.loads(stored_models)
        stored = json.loads(stored_frontmatter)
        tiers, frontmatter = node_models_as_tiers(models, stored)
        if (tiers, frontmatter) == (models, stored):
            continue
        # Serialised as the node writer serialises them, so the row reads as one it wrote.
        conn.execute(
            "UPDATE nodes SET acceptable_models = ?, frontmatter_json = ? WHERE id = ?",
            (json.dumps(tiers), json.dumps(frontmatter), node_id),
        )
        conn.execute(
            "UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?",
            (json.dumps(frontmatter), node_id),
        )


# Every migration keeps each `leases` row whole, all thirteen columns and `token` included, and
# leaves `last_heartbeat` where it was: `tm db migrate` runs with steps in flight, and each closes
# after it with the agent and token it claimed with. tests/integration/test_migrate_held_lease.py
# holds it.
STATE_MIGRATIONS: dict[int, str | Callable[[sqlite3.Connection], Rewrite | None]] = {
    2: "ALTER TABLE nodes ADD COLUMN rev INTEGER NOT NULL DEFAULT 0;\n" + NODE_REV_TRIGGERS_SQL,
    3: _rebuild_nodes(_NODES_BODY_SQL_V3, _NODE_COLUMNS_V2),
    4: _rebuild_nodes(
        _NODES_BODY_SQL_V4,
        _NODE_COLUMNS_V2.replace(", merge, ", ", IIF(merge = 'parent', 'parent', 'spec'), "),
    ),
    5: f"ALTER TABLE nodes ADD COLUMN {_ON_TARGET_COLUMN};\n"
    + "UPDATE nodes SET on_target = 1 WHERE status IN ('LANDED', 'COMPLETED') "
    + "OR (status = 'REVIEWING' AND claimed_from = 'LANDED') "
    + "OR (kind IN ('plan', 'spec') "
    + "AND status IN ('REVIEWING', 'REVIEWED', 'FIXING', 'FIXED', 'MERGING') "
    + "AND 'reject' IN (outcome, fix_for) AND outcome IS NOT 'merge_failed' "
    + "AND claimed_from IS NOT 'IMPLEMENTED' "
    + "AND EXISTS (SELECT 1 FROM jobs WHERE jobs.node_id = nodes.id "
    + "AND jobs.kind = 'land' AND jobs.state = 'succeeded'));\n",
    6: _FINDINGS_SQL,
    7: _CHECKS_TABLE_SQL_V7 + _CHECKS_TRIGGERS_SQL + _NOTES_SQL,
    # Rebuilt the way `nodes` is, so its CHECK takes `waived`; dropping the table drops its
    # triggers, which the trigger script recreates.
    8: f"CREATE TABLE node_checks_new ({_CHECKS_BODY_SQL};\n"
    + "INSERT INTO node_checks_new SELECT node_id, number, deleted, result, test FROM node_checks;\n"
    + "DROP TABLE node_checks;\n"
    + "ALTER TABLE node_checks_new RENAME TO node_checks;\n"
    + _CHECKS_TRIGGERS_SQL,
    9: _RESERVATIONS_SQL,
    10: claude_ids_as_tiers_in_nodes,
    11: _MIGRATION_11,
    12: migration_12,
}

# cache.db is never migrated, so a reader or writer runs this statement itself before it touches
# the table.
VERIFY_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS verify_runs (
    repo TEXT NOT NULL,
    commit_sha TEXT NOT NULL,
    row_key TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (repo, commit_sha, row_key)
)
"""

# A record of each gate run's times: no landing reads it as a gate result. Created on use, as
# verify_runs is.
GATE_RUNS_SQL = """
CREATE TABLE IF NOT EXISTS gate_runs (
    repo TEXT NOT NULL,
    tree_sha TEXT NOT NULL,
    template_hash TEXT NOT NULL,
    which TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    seconds REAL NOT NULL,
    tests_ran INTEGER NOT NULL,
    slowest_json TEXT NOT NULL,
    ran_at TIMESTAMP NOT NULL,
    PRIMARY KEY (repo, tree_sha, template_hash, which)
)
"""

# Derived results only: dropping this database loses time, never state.
CACHE_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS gate_baselines (
    repo TEXT NOT NULL,
    target_sha TEXT NOT NULL,
    template_hash TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    failing_json TEXT,
    tail TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (repo, target_sha, template_hash)
);

CREATE TABLE IF NOT EXISTS condition_results (
    node_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    command_hash TEXT NOT NULL,
    exit_code INTEGER NOT NULL,
    checked_at TIMESTAMP NOT NULL,
    PRIMARY KEY (node_id, idx)
);

{VERIFY_RUNS_SQL};

{GATE_RUNS_SQL};
"""


def vec_nodes_sql(dimensions: int) -> str:
    # No primary key: a node holds one vector per title, section and chunk.
    return f"""
    CREATE VIRTUAL TABLE IF NOT EXISTS vec_nodes USING vec0(
        node_id TEXT,
        target_type TEXT,
        section_key TEXT,
        embedding FLOAT[{dimensions}] DISTANCE_METRIC=cosine
    );
    """


LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ledger_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    actor_id TEXT NOT NULL,
    command TEXT NOT NULL,
    target_id TEXT,
    payload_json TEXT NOT NULL DEFAULT '{}',
    diff_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_ledger_target ON ledger_events(target_id);
"""
