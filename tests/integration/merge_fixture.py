"""An estate at the state schema before the merge words, holding every shape a tm that still said
"land" could store, built the way `test_upgrade_from_0_3_28` builds its old estate: a current
estate taken back by `without_step`, then given the rows the older tm wrote."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import yaml
from support.proofs import prove_estate
from support.schemas import without_step

from integration.test_investigate_upgrade import ok

STEP = "0005_merge_words"
RUN = "RUN-T"
SPEC_MERGE = (
    "2026-11-30 10:00 .: merged on main\nsquash: . abc1234\nsquash: web def5678\n"
    "2026-11-30 11:00 .: merged on main\nsquash: . fedcba9"
)
SQUASHES = "squash commits are . fedcba9, web def5678"
# Each node whose review or fix is owed, and the status it held.
OWED = {
    "OLD-SPEC": "LANDED",
    "OLD-CLAIMED": "REVIEWING",
    "OLD-RESUME": "FAILED",
    "OLD-PLAN": "REVIEWED",
}
DONE = "OLD-DONE"
LAND_STEPS = {
    "land-start": "start",
    "land-gate": "gate",
    "land-push": "push",
    "land-verify": "verify",
}
PHASES = [
    {
        "step": "start",
        "started_at": "2026-12-01T10:00:00+00:00",
        "ended_at": "2026-12-01T10:00:05+00:00",
        "outcome": "gate",
        "parts": [],
    },
    {
        "step": "push",
        "started_at": "2026-12-01T10:00:05+00:00",
        "ended_at": None,
        "outcome": None,
        "parts": [
            {"name": "after_land", "started_at": "2026-12-01T10:00:06+00:00"},
            {"name": "push", "started_at": "2026-12-01T10:00:07+00:00"},
        ],
    },
]
UNITS = [["origin/main", f"tm/{DONE}", "core"]]
LEDGER = [
    ("task complete", DONE, {"status": "COMPLETED"}, {"status": ["IMPLEMENTED", "COMPLETED"]}),
    ("job land", DONE, {"event": "landed", "job": "land-push"}, {}),
    ("job land", DONE, {"event": "parked", "job": "land-gate"}, {}),
]
# A frontmatter that names `land_on` only in a value, which the step leaves as it is.
LAND_ON_IN_A_VALUE = {"note": "its spec set land_on by hand"}


def state_db(root: Path) -> Path:
    return root / ".taskmanager" / "state.db"


def stored_node(
    conn: sqlite3.Connection, node_id: str, kind: str, status: str, **columns: object
) -> None:
    names = ["id", "kind", "title", "status", *columns]
    conn.execute(
        f"INSERT INTO nodes ({', '.join(names)}) VALUES ({', '.join('?' * len(names))})",
        (node_id, kind, node_id, status, *columns.values()),
    )
    conn.execute(
        "INSERT INTO nodes_fts (rowid, node_id, title, frontmatter_text, content_text) "
        "SELECT rowid, id, title, frontmatter_json, '' FROM nodes WHERE id = ?",
        (node_id,),
    )


def stored_lease(conn: sqlite3.Connection, node_id: str, action: str) -> None:
    now = datetime.now(tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO leases (task_id, agent_id, session_id, worktree_path, branch_name, "
        "acquired_at, last_heartbeat, ttl_seconds, action, model, token) "
        "VALUES (?, 'agent', 's', ?, ?, ?, ?, 3600, ?, 'standard', 'tok')",
        (node_id, f"/wt/{node_id}", f"tm/{node_id}", now, now, action),
    )
    conn.execute(
        "INSERT INTO file_locks (domain, file_path, scope, task_id, lock_type) "
        "VALUES ('main', ?, '', ?, 'exclusive')",
        (f"src/{node_id}.py", node_id),
    )


def _stored_before_the_step(conn: sqlite3.Connection) -> None:
    without_step(conn, STEP)
    stored_node(conn, DONE, "task", "COMPLETED", on_target=1)
    stored_node(
        conn,
        "OLD-SPEC",
        "spec",
        "LANDED",
        on_target=1,
        land_order=json.dumps(["web", "core"]),
        frontmatter_json=json.dumps({"land_on": "release", "note": "kept"}),
    )
    conn.execute(
        "INSERT INTO node_sections (node_id, section_key, ordinal, header, content) "
        "VALUES ('OLD-SPEC', 'merge', 1, '## Merge', ?)",
        (SPEC_MERGE,),
    )
    conn.execute("UPDATE nodes_fts SET content_text = ? WHERE node_id = 'OLD-SPEC'", (SPEC_MERGE,))
    stored_node(conn, "OLD-CLAIMED", "task", "REVIEWING", claimed_from="LANDED", on_target=1)
    stored_node(conn, "OLD-RESUME", "task", "FAILED", resume_at="LANDED")
    stored_node(
        conn,
        "OLD-PLAN",
        "plan",
        "REVIEWED",
        outcome="reject",
        on_target=1,
        frontmatter_json=json.dumps(LAND_ON_IN_A_VALUE),
    )
    stored_lease(conn, "OLD-CLAIMED", "review")
    for job_id, step in LAND_STEPS.items():
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat, "
            "phases_json) VALUES (?, 'land', ?, 'core', 'main', 'needs_agent', ?, "
            "'2026-12-01 10:00:00', ?)",
            (job_id, DONE, step, json.dumps(PHASES) if job_id == "land-push" else "[]"),
        )
    conn.execute(
        "INSERT INTO jobs (id, kind, node_id, repo, target, state, step, heartbeat, result_json) "
        "VALUES ('sync-parked', 'sync', ?, 'core', 'main', 'needs_agent', 'gate', "
        "'2026-12-01 10:00:00', ?)",
        (DONE, json.dumps({"units": UNITS})),
    )
    conn.execute(
        "INSERT INTO node_conditions (node_id, idx, needs, command, stage) "
        "VALUES (?, 1, 'a tag', 'true', 'landing')",
        (DONE,),
    )
    conn.execute(
        "INSERT INTO node_findings (node_id, number, source, severity, at, breaks) "
        "VALUES (?, 1, 'landing', 'blocking', 'a.py', 'the merge broke it')",
        (DONE,),
    )


def _ledger_before_the_step(audit: Path) -> None:
    with closing(sqlite3.connect(audit)) as conn:
        for command, target, payload, diff in LEDGER:
            conn.execute(
                "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, "
                "payload_json, diff_json) VALUES ('2026-12-01 09:00:00', 'agent', ?, ?, ?, ?)",
                (command, target, json.dumps(payload), json.dumps(diff)),
            )
        conn.commit()


def _config_before_the_step(root: Path) -> None:
    path = root / ".taskmanager" / "config.yaml"
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    document["repos"]["core"]["after_land"] = "true"
    path.write_text(yaml.safe_dump(document), encoding="utf-8")


def build(root: Path) -> None:
    doc = {
        "spec": {"id": "RUN", "title": "RUN", "review": False, "fix": False},
        "tasks": [
            {"id": RUN, "title": "run", "target_repo": "core", "review": False, "fix": False}
        ],
    }
    (root / "RUN.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(root, "import", "--file", str(root / "RUN.json"))
    ok(root, "verify", "add", RUN, "-t", "file_exists", "--target", "run.py")
    prove_estate(root)
    with closing(sqlite3.connect(state_db(root))) as conn:
        _stored_before_the_step(conn)
        conn.commit()
    _ledger_before_the_step(root / ".taskmanager" / "audit.db")
    _config_before_the_step(root)
