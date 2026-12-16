"""The state schema tm 0.3.30 left, at its last version, 23: what every step builds on."""

from typing import Final

# Literal, enum CHECKs included, so a later change to an enum or a table body reaches a database
# only through a step. Its quoting and column order are what the 0.3.30 migrations wrote, so an
# estate migrated there and a fresh one store the same `sqlite_master.sql`.
BASELINE_SQL: Final = """
CREATE TABLE IF NOT EXISTS "nodes" (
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
        claimed_from IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED', 'LANDED', 'FAILED')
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
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, rev INTEGER NOT NULL DEFAULT 0, on_target INTEGER NOT NULL DEFAULT 0 CHECK (on_target IN (0, 1)),
    investigations INTEGER NOT NULL DEFAULT 0 CHECK (investigations >= 0),
    resume_at TEXT CHECK (resume_at IN ('READY', 'IMPLEMENTED', 'REVIEWED', 'FIXED', 'LANDED')), fix_disputed INTEGER NOT NULL DEFAULT 0 CHECK (fix_disputed IN (0, 1)),
    CHECK ((status = 'INVESTIGATING') = (claimed_from IS 'FAILED')),
    CHECK (fix <= review),
    CHECK ((kind = 'decision' AND status IN ('OPEN', 'ANSWERED', 'WITHDRAWN')) OR (kind <> 'decision' AND status IN ('READY', 'IMPLEMENTING', 'IMPLEMENTED', 'REVIEWING', 'REVIEWED', 'FIXING', 'FIXED', 'MERGING', 'INVESTIGATING', 'LANDED', 'COMPLETED', 'FAILED', 'DEFERRED', 'ABANDONED', 'SUPERSEDED')))
);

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
    metadata_json TEXT NOT NULL DEFAULT '{}', stage TEXT NOT NULL DEFAULT 'claim' CHECK (stage IN ('claim', 'landing')),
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
CREATE TABLE IF NOT EXISTS "leases" (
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
, investigate_hash TEXT, claim_ready_at TIMESTAMP);

CREATE TABLE IF NOT EXISTS file_locks (
    file_path TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES leases(task_id) ON DELETE CASCADE,
    lock_type TEXT NOT NULL DEFAULT 'write'
);

CREATE TABLE IF NOT EXISTS "jobs" (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('land', 'sync', 'command')),
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    repo TEXT NOT NULL,
    target TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('running', 'needs_agent', 'succeeded', 'own_defect', 'condition_unmet', 'expired', 'failed')),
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

CREATE TABLE IF NOT EXISTS node_findings (
    node_id TEXT NOT NULL REFERENCES nodes(id) ON DELETE CASCADE,
    number INTEGER NOT NULL CHECK (number > 0),
    source TEXT NOT NULL CHECK (source IN ('review', 'landing')),
    severity TEXT NOT NULL CHECK (severity IN ('blocking', 'minor')),
    at TEXT NOT NULL CHECK (trim(at) <> ''),
    breaks TEXT NOT NULL CHECK (trim(breaks) <> ''),
    state TEXT NOT NULL DEFAULT 'open' CHECK (state IN ('open', 'closed', 'disputed')),
    answer TEXT, tip TEXT, ruling TEXT CHECK (ruling IN ('upheld', 'dismissed', 'minor')), ruled_by TEXT,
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

CREATE TABLE IF NOT EXISTS reservations (
    node_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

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
