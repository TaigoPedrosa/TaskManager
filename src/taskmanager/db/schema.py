import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from enum import StrEnum
from typing import Any, Final

from taskmanager.core.enums import VerificationType
from taskmanager.core.models.verification import NodeVerification
from taskmanager.core.status import (
    DecisionStatus,
    FindingSource,
    FindingState,
    JobKind,
    JobState,
    Ruling,
    Severity,
    Status,
)
from taskmanager.db.cache_schema import CACHE_SCHEMA_SQL, GATE_RUNS_SQL, VERIFY_RUNS_SQL
from taskmanager.db.strip import Rewrite, migration_12
from taskmanager.db.utils import to_db_timestamp

__all__ = ["CACHE_SCHEMA_SQL", "GATE_RUNS_SQL", "VERIFY_RUNS_SQL"]

# audit.db and cache.db: neither has moved past its first shape yet.
SCHEMA_VERSION = 1

# state.db: bumped and migrated separately, since it changes far more often than the ledger
# or the cache.
STATE_SCHEMA_VERSION = 25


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

_NODES_BODY_SQL_V12 = (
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
# A fix that closed with a blocking finding disputed, whose dispute only a verdict reads. Schema 13
# adds it after `resume_at`, where `ALTER TABLE ... ADD COLUMN` writes it.
_FIX_DISPUTED_COLUMN = "fix_disputed INTEGER NOT NULL DEFAULT 0 CHECK (fix_disputed IN (0, 1))"
_NODES_BODY_SQL = _NODES_BODY_SQL_V12.replace(
    "'LANDED')),\n    CHECK ((status",
    f"'LANDED')), {_FIX_DISPUTED_COLUMN},\n    CHECK ((status",
)

# Which of a node's steps an edge holds: `landing` holds only its merge step, and only on the node
# that declares it. Schema 14 adds it after `metadata_json`, where `ALTER TABLE ... ADD COLUMN`
# writes it; archive.db's `external_relations` takes the same column.
RELATION_STAGE_COLUMN: Final = (
    "stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'landing'))"
)

# Schema 19 adds `investigate_hash`, what an investigate claim read of its node, null on a lease
# claimed before it, where `ALTER TABLE ... ADD COLUMN` writes it; schema 11 rebuilt the table in
# the shape it had until then.
_INVESTIGATE_HASH_COLUMN: Final = "investigate_hash TEXT"
_LEASES_BODY_SQL_V18 = """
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
# Schema 21 adds `claim_ready_at`, the moment a claim finished: every worktree it cuts is cut and
# its result is computed. Null while the claim runs; schema 21 stamps a lease that already exists
# with its `acquired_at`, since its claim ended before the column did.
_CLAIM_READY_COLUMN: Final = "claim_ready_at TIMESTAMP"
_LEASES_BODY_SQL = (
    _LEASES_BODY_SQL_V18.removesuffix(")") + f", {_INVESTIGATE_HASH_COLUMN}, {_CLAIM_READY_COLUMN})"
)

# Schema 6's table, which the migration that adds it replays. Its `rev` triggers live here, not
# with the others: those are replayed by migrations older than it.
_FINDINGS_SQL_V6 = f"""CREATE TABLE IF NOT EXISTS node_findings (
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

# The tip a finding was filed against, as JSON by repository. Schema 16 adds it after `answer`,
# where `ALTER TABLE ... ADD COLUMN` writes it; schema 18 drops `rule`, whose line
# `ALTER TABLE ... DROP COLUMN` takes out whole; schema 20 adds the owner's ruling and the
# decision that carried it after `tip`.
_FINDING_TIP_COLUMN = "tip TEXT"
_FINDING_RULING_COLUMNS: Final = (
    f"ruling TEXT CHECK (ruling IN ({_values(Ruling)}))",
    "ruled_by TEXT",
)
_FINDINGS_SQL = _FINDINGS_SQL_V6.replace(
    "    answer TEXT,\n",
    f"    answer TEXT, {', '.join((_FINDING_TIP_COLUMN, *_FINDING_RULING_COLUMNS))},\n",
).replace("    rule TEXT,\n", "")

# The deletions an implement or fix step's red-check ran, which schema 7 wrote, schema 8 rebuilt
# to take `waived` and schema 18 drops; spelled out, so the migrations replay what they meant.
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
_CHECKS_BODY_SQL = """
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    deleted TEXT NOT NULL CHECK (trim(deleted) <> ''),
    result TEXT NOT NULL CHECK (result IN ('red', 'green', 'waived')),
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

# Every run of a verification row, appended: the latest per row and commit wins. Keyed by the
# row's `row_key`, never its id, so a re-import that renumbers the rows keeps their results.
_RESULTS_SQL_V15 = """
CREATE TABLE IF NOT EXISTS verification_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    row_key TEXT NOT NULL,
    commit_sha TEXT,
    on_own_branch INTEGER NOT NULL CHECK (on_own_branch IN (0, 1)),
    passed INTEGER NOT NULL CHECK (passed IN (0, 1)),
    timed_out INTEGER NOT NULL CHECK (timed_out IN (0, 1)),
    ran_at TIMESTAMP NOT NULL,
    ran_by TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_verification_results_row
ON verification_results (node_id, row_key);

CREATE TRIGGER IF NOT EXISTS trg_verification_results_rev_ins
AFTER INSERT ON verification_results
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = NEW.node_id;
END;

CREATE TRIGGER IF NOT EXISTS trg_verification_results_rev_del
AFTER DELETE ON verification_results
BEGIN
    UPDATE nodes SET rev = rev + 1 WHERE id = OLD.node_id;
END;
"""

# Schema 24 adds the row's own start and wall seconds, null for a row that never ran. The fresh
# table spells them where `ALTER TABLE ... ADD COLUMN` writes them, so a migrated table and a
# fresh one read alike.
_RESULT_TIMING_COLUMNS: Final = ("started_at TIMESTAMP", "seconds REAL")
_RESULTS_SQL = _RESULTS_SQL_V15.replace(
    "    ran_by TEXT NOT NULL\n);",
    f"    ran_by TEXT NOT NULL\n, {', '.join(_RESULT_TIMING_COLUMNS)});",
)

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

# Built from the enums, as `nodes` is. Schema 17 rebuilds the table so its CHECKs take the
# `command` kind and the `failed` state; `rowid` is copied because every reader orders by it.
_JOBS_BODY_SQL_V17 = f"""
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ({_values(JobKind)})),
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ({_values(JobState)})),
    step TEXT,
    worktree TEXT,
    pid INTEGER,
    heartbeat TIMESTAMP NOT NULL,
    result_json TEXT NOT NULL DEFAULT '{{}}'
)"""
# Schema 25 adds a landing's start, end and phases. The fresh table spells them where
# `ALTER TABLE ... ADD COLUMN` writes them, so a migrated table and a fresh one read alike.
_JOB_TIME_COLUMNS: Final = (
    "started_at TIMESTAMP",
    "ended_at TIMESTAMP",
    "phases_json TEXT NOT NULL DEFAULT '[]'",
)
_JOBS_BODY_SQL = _JOBS_BODY_SQL_V17.removesuffix("\n)") + f"\n, {', '.join(_JOB_TIME_COLUMNS)})"
_JOBS_INDEX_SQL = "CREATE INDEX IF NOT EXISTS idx_jobs_node ON jobs(node_id);\n"
_JOB_COLUMNS = (
    "rowid, id, kind, node_id, repo, target, state, step, worktree, pid, heartbeat, result_json"
)
_MIGRATION_17 = (
    "PRAGMA legacy_alter_table = ON;\n"
    + f"CREATE TABLE jobs_new ({_JOBS_BODY_SQL_V17};\n"
    + f"INSERT INTO jobs_new ({_JOB_COLUMNS}) SELECT {_JOB_COLUMNS} FROM jobs;\n"
    + "DROP TABLE jobs;\n"
    + "ALTER TABLE jobs_new RENAME TO jobs;\n"
    + "PRAGMA legacy_alter_table = OFF;\n"
    + _JOBS_INDEX_SQL
)

# Quoted because `ALTER TABLE ... RENAME TO` writes the new name quoted, so a fresh estate and
# one the migrations below rebuilt store byte-identical `sqlite_master.sql` for `nodes` and
# `jobs`.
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
    metadata_json TEXT NOT NULL DEFAULT '{}', """
    + RELATION_STAGE_COLUMN
    + """,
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

CREATE TABLE IF NOT EXISTS "jobs" ("""
    + _JOBS_BODY_SQL
    + ";\n\n"
    + _JOBS_INDEX_SQL
    + """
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
    + _NOTES_SQL
    + _RESERVATIONS_SQL
    + _RESULTS_SQL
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
    _NODES_BODY_SQL_V12.replace(_INVESTIGATION_COLUMNS + "\n", "")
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
    + f"CREATE TABLE nodes_new ({_NODES_BODY_SQL_V12};\n"
    + f"INSERT INTO nodes_new ({_NODE_COLUMNS_V10}, investigations) "
    + f"SELECT {_NODE_COLUMNS_V10}, {_ANSWERED_FAILURES} FROM nodes;\n"
    + "DROP TABLE nodes;\n"
    + "ALTER TABLE nodes_new RENAME TO nodes;\n"
    + f"CREATE TABLE leases_new ({_LEASES_BODY_SQL_V18};\n"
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


def _migration_14(conn: sqlite3.Connection) -> None:
    conn.execute(f"ALTER TABLE node_relations ADD COLUMN {RELATION_STAGE_COLUMN}")
    has_external = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'external_relations'"
    ).fetchone()
    if has_external:
        conn.execute(f"ALTER TABLE external_relations ADD COLUMN {RELATION_STAGE_COLUMN}")


_FINDING_FIELDS_V17: Final = (
    "node_id", "number", "source", "severity", "at", "breaks", "rule", "state", "answer"
)  # fmt: skip


def _findings_hash(conn: sqlite3.Connection, node_id: str, fields: tuple[str, ...]) -> str:
    """The hash a review claim stores of `node_id`'s findings, read as a `Finding` of `fields`
    dumps them: `engine.claims.findings._hash_of`, below the engine layer."""
    rows = conn.execute(
        f"SELECT {', '.join(fields)} FROM node_findings WHERE node_id = ? ORDER BY number",
        (node_id,),
    ).fetchall()
    dumped = [dict(zip(fields, row, strict=True)) for row in rows]
    return hashlib.sha256(json.dumps(dumped, sort_keys=True).encode()).hexdigest()


def _migration_18(conn: sqlite3.Connection) -> Rewrite:
    """Each finding's rule becomes the last line of its text, `rule: <text>`, and the column and
    the checks table go. A review claimed before it closes after it: its stored findings hash is
    read again in the new shape when nothing was recorded since the claim, so the close still
    reads its findings as unchanged."""
    unchanged = [
        node_id
        for node_id, held in conn.execute(
            "SELECT task_id, review_hash FROM leases "
            "WHERE action = 'review' AND review_hash IS NOT NULL"
        ).fetchall()
        if _findings_hash(conn, node_id, _FINDING_FIELDS_V17) == held
    ]
    folded = conn.execute(
        "SELECT node_id, number FROM node_findings WHERE trim(COALESCE(rule, '')) <> '' "
        "ORDER BY node_id, number"
    ).fetchall()
    conn.execute(
        "UPDATE node_findings SET breaks = breaks || char(10) || 'rule: ' || rule "
        "WHERE trim(COALESCE(rule, '')) <> ''"
    )
    conn.execute("ALTER TABLE node_findings DROP COLUMN rule")
    (checks,) = conn.execute("SELECT COUNT(*) FROM node_checks").fetchone()
    conn.execute("DROP TABLE node_checks")
    fields = tuple(f for f in _FINDING_FIELDS_V17 if f != "rule")
    for node_id in unchanged:
        conn.execute(
            "UPDATE leases SET review_hash = ? WHERE task_id = ?",
            (_findings_hash(conn, node_id, fields), node_id),
        )
    lines = [
        f"{node_id} #{number}: the finding's rule is now its text's last line"
        for node_id, number in folded
    ]
    if checks:
        lines.append(f"dropped the checks table and the {checks} row(s) it held")
    return Rewrite(rows=[], document=None, lines=lines, wrappers=[])


# The `ran_by` of the red a migration records for a row: no run, so no reader shows it as one.
MIGRATED_PROOF: Final = "migration"


def _migration_22(conn: sqlite3.Connection) -> None:
    """Every row stored before discovery held unproved tasks gets the red that proves it, so an
    upgrade holds no task its planner already proved by hand."""
    ran_at = to_db_timestamp()
    for node_id, kind, target, pattern, query in conn.execute(
        "SELECT node_id, verification_type, target_path, expected_pattern, codegraph_query_json "
        "FROM node_verifications ORDER BY id"
    ).fetchall():
        row = NodeVerification(
            node_id=node_id,
            verification_type=VerificationType(kind),
            target_path=target,
            expected_pattern=pattern,
            codegraph_query_json=query,
        )
        conn.execute(
            "INSERT INTO verification_results (node_id, row_key, commit_sha, on_own_branch, "
            "passed, timed_out, ran_at, ran_by) VALUES (?, ?, NULL, 0, 0, 0, ?, ?)",
            (node_id, row.row_key, ran_at, MIGRATED_PROOF),
        )


def rekey_failed_decision(frontmatter: dict[str, Any]) -> bool:
    """A failed decision's `investigate` option, and the answer that chose it, keyed `reopen`;
    whether `frontmatter` was one."""
    decision = frontmatter.get("decision") or {}
    options = decision.get("options") or []
    if {o.get("key") for o in options} != {"abandon", "investigate"}:
        return False
    if decision.get("raised_by") != decision.get("subject"):
        return False
    for option in options:
        if option["key"] == "investigate":
            option["key"] = "reopen"
    answer = decision.get("answer")
    if answer and answer.get("option") == "investigate":
        answer["option"] = "reopen"
    return True


def _migration_23(conn: sqlite3.Connection) -> Rewrite:
    """Every stored failed decision keys its `investigate` option `reopen`."""
    lines = []
    for node_id, stored in conn.execute(
        "SELECT id, frontmatter_json FROM nodes WHERE kind = 'decision'"
    ).fetchall():
        frontmatter = json.loads(stored)
        if not rekey_failed_decision(frontmatter):
            continue
        text = json.dumps(frontmatter)
        conn.execute("UPDATE nodes SET frontmatter_json = ? WHERE id = ?", (text, node_id))
        conn.execute("UPDATE nodes_fts SET frontmatter_text = ? WHERE node_id = ?", (text, node_id))
        lines.append(f"{node_id}: the option keyed investigate is keyed reopen")
    return Rewrite(rows=[], document=None, lines=lines, wrappers=[])


# Every migration keeps each `leases` row whole, every column and `token` included, and leaves
# `last_heartbeat` where it was: `tm db migrate` runs with steps in flight, and each closes after
# it with the agent and token it claimed with. tests/integration/test_migrate_held_lease.py holds
# it. Schema 18 alone writes a column, a review's `review_hash`, as the same findings hash read in
# the shape it leaves them.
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
    6: _FINDINGS_SQL_V6,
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
    13: f"ALTER TABLE nodes ADD COLUMN {_FIX_DISPUTED_COLUMN};\n",
    14: _migration_14,
    15: _RESULTS_SQL_V15,
    16: f"ALTER TABLE node_findings ADD COLUMN {_FINDING_TIP_COLUMN};\n",
    17: _MIGRATION_17,
    18: _migration_18,
    19: f"ALTER TABLE leases ADD COLUMN {_INVESTIGATE_HASH_COLUMN};\n",
    20: "".join(f"ALTER TABLE node_findings ADD COLUMN {c};\n" for c in _FINDING_RULING_COLUMNS),
    21: (
        f"ALTER TABLE leases ADD COLUMN {_CLAIM_READY_COLUMN};\n"
        "UPDATE leases SET claim_ready_at = acquired_at;\n"
    ),
    22: _migration_22,
    23: _migration_23,
    24: "".join(
        f"ALTER TABLE verification_results ADD COLUMN {c};\n" for c in _RESULT_TIMING_COLUMNS
    ),
    25: "".join(f"ALTER TABLE jobs ADD COLUMN {c};\n" for c in _JOB_TIME_COLUMNS),
}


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
