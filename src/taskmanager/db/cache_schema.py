# cache.db is never migrated, so a reader or writer runs this statement itself before it touches
# the table. A pass is keyed by the tree it read, so a commit holding the same tree reuses it.
VERIFY_PASSES_SQL = """
CREATE TABLE IF NOT EXISTS verify_passes (
    repo TEXT NOT NULL,
    tree_sha TEXT NOT NULL,
    row_key TEXT NOT NULL,
    seconds REAL NOT NULL,
    PRIMARY KEY (repo, tree_sha, row_key)
)
"""
# A cache.db made before passes were keyed by tree loses its commit-keyed table on first use.
DROP_VERIFY_RUNS_SQL = "DROP TABLE IF EXISTS verify_runs"
# A record of each gate run's times: no landing reads it as a gate result. Created on use, as
# verify_passes is.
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

# A cache.db made before baselines kept their test count gains the column on first use; its
# older rows hold null, a count no one read.
GATE_BASELINES_TESTS_RAN_SQL = "ALTER TABLE gate_baselines ADD COLUMN tests_ran INTEGER"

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
    tests_ran INTEGER,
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

{VERIFY_PASSES_SQL};

{DROP_VERIFY_RUNS_SQL};

{GATE_RUNS_SQL};
"""
