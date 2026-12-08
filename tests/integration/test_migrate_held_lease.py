"""`tm db migrate` run while steps hold their leases keeps each lease whole, and the step in flight
closes after it with the agent and token it claimed with."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from support.owned import worked

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.commands.setup import _web_restart_command as web_restart_command
from taskmanager.cli.common import _claims
from taskmanager.cli.common import _live_web_record as live_web_record
from taskmanager.cli.main import main
from taskmanager.db.schema import STATE_SCHEMA_VERSION
from taskmanager.engine.archive import archive_path

from .test_investigate_upgrade import downgrade_to_schema_10, ok, rows

TASK = "S1-P-held"
PARKED = "S1-P-parked"
LEASE_COLUMNS = (
    "task_id, agent_id, session_id, account_id, worktree_path, branch_name, acquired_at, "
    "last_heartbeat, ttl_seconds, action, review_hash, model, token"
)


def said(res: Result) -> str:
    return " ".join(res.stdout.split())


def console(
    root: Path,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int | str | None, str]:
    """`argv` through the console entry, which prints a schema refusal as its message."""
    monkeypatch.setattr(sys, "argv", ["tm", *argv, "-C", str(root)])
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        main()
    out, err = capsys.readouterr()
    assert out == ""
    return exited.value.code, " ".join(err.split())


def build(root: Path) -> None:
    doc = {
        "spec": {"id": "S1", "title": "S1"},
        "plans": [
            {
                "id": "S1-P",
                "title": "P",
                "tasks": [{"id": TASK, "title": "held"}, {"id": PARKED, "title": "parked"}],
            }
        ],
    }
    (root / "S1.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(root, "import", "--file", str(root / "S1.json"))
    for node_id in (TASK, PARKED):
        ok(root, "task", "update", node_id, "--repo", "core")


@pytest.fixture
def claimed(tmp_path: Path) -> tuple[Path, str]:
    """An estate whose task `TASK` is claimed for implement by `agent-a`, with the claim's token."""
    root = copied("migrate-held-lease", build, tmp_path / "estate")
    claim = ok(
        root,
        "task",
        "start",
        TASK,
        "--agent",
        "agent-a",
        "--session",
        "sess-1",
        "--worktree-dir",
        str(root / "wt"),
        "--harness",
        "claude-code",
        "--json",
    )
    return root, json.loads(claim.stdout)["token"]


def migrated_line(root: Path, found: int = 10) -> str:
    backup = root / ".taskmanager" / f"state.db.schema{found}.bak"
    return (
        f"Migrated state.db from schema {found} to {STATE_SCHEMA_VERSION}; the schema-{found} "
        f"copy is {backup}"
    )


def test_a_step_refused_by_the_old_schema_closes_with_its_token_once_tm_db_migrate_keeps_its_lease(
    claimed: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, token = claimed
    state_db = root / ".taskmanager" / "state.db"
    downgrade_to_schema_10(state_db)
    owner = ["--agent", "agent-a", "--token", token]

    code, refused = console(root, ["task", "heartbeat", TASK, *owner], monkeypatch, capsys)

    assert code == 1
    assert refused == (
        "state.db is schema 10; run `tm db migrate`, which copies it to "
        f"{root / '.taskmanager' / 'state.db.schema10.bak'} and then migrates it to schema "
        f"{STATE_SCHEMA_VERSION} keeping every lease, then run this command again"
    )

    migrated = ok(root, "db", "migrate")

    assert said(migrated) == (
        f"{migrated_line(root)} Kept the lease of {TASK} (agent-a): its step closes with this tm"
    )
    ok(root, "task", "heartbeat", TASK, *owner)
    worked(_claims(root), TASK)
    ok(root, "verify", "run", TASK, "--ref", f"tm/{TASK}")
    ok(root, "task", "complete", TASK, *owner)
    assert json.loads(ok(root, "task", "get", TASK, "--json").stdout)["status"] == "IMPLEMENTED"


def leases(state_db: Path) -> tuple[list[str], list[tuple[Any, ...]]]:
    conn = sqlite3.connect(state_db)
    try:
        columns = [r[1] for r in conn.execute("PRAGMA table_info(leases)")]
        return columns, conn.execute(
            f"SELECT {LEASE_COLUMNS} FROM leases ORDER BY task_id"
        ).fetchall()
    finally:
        conn.close()


def process_start(pid: int) -> str:
    # Field 22 of /proc/<pid>/stat, counted after the parenthesised command name.
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]


def write_web_record(
    root: Path, pid: int, started: str | None, url: str = "http://127.0.0.1:6701"
) -> None:
    (root / ".taskmanager" / "web.json").write_text(
        json.dumps({"pid": pid, "url": url, "started": started}), encoding="utf-8"
    )


def test_tm_db_migrate_keeps_every_column_of_a_live_and_a_parked_lease_and_names_a_live_server(
    claimed: tuple[Path, str],
) -> None:
    root, _ = claimed
    state_db = root / ".taskmanager" / "state.db"
    downgrade_to_schema_10(state_db)
    conn = sqlite3.connect(state_db)
    try:
        # A landing parked for an agent: no TTL, so it reads live however long ago it beat.
        conn.execute(
            f"INSERT INTO leases ({LEASE_COLUMNS}) VALUES "
            "(?, 'lander', 'sess-2', 'acct', '/wt/parked', 'tm/parked', ?, ?, NULL, 'merge', "
            "'rh', 'strong', 'tok-parked')",
            (
                PARKED,
                datetime(2000, 1, 1, tzinfo=UTC).isoformat(),
                datetime(2000, 1, 2, tzinfo=UTC).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    columns, before = leases(state_db)
    assert columns == LEASE_COLUMNS.split(", ")
    assert [row[0] for row in before] == [TASK, PARKED]
    assert before[0][8] is not None and before[1][8] is None
    shutil.copyfile(state_db, archive_path(root))
    write_web_record(root, os.getpid(), process_start(os.getpid()), "http://desktop:6702")

    migrated = ok(root, "db", "migrate")

    assert rows(state_db, "PRAGMA user_version") == [(STATE_SCHEMA_VERSION,)]
    archive_backup = root / ".taskmanager" / "archive.db.schema10.bak"
    assert said(migrated) == (
        f"{migrated_line(root)} "
        f"Kept the leases of {TASK} (agent-a), {PARKED} (lander): their steps close with this tm "
        f"tm web (pid {os.getpid()}) may still run the code it started with: "
        f"`tm web stop -C {root}`, then `{web_restart_command('http://desktop:6702', root)}` "
        f"Migrated archive.db from schema 10 to {STATE_SCHEMA_VERSION}; the schema-10 copy is "
        f"{archive_backup}"
    )
    assert leases(state_db) == ([*columns, "investigate_hash", "claim_ready_at"], before)
    assert rows(state_db, "SELECT investigate_hash FROM leases") == [(None,), (None,)]
    assert rows(state_db, "SELECT claim_ready_at = acquired_at FROM leases") == [(1,), (1,)]


@pytest.mark.parametrize(
    ("url", "restart"),
    [
        ("http://127.0.0.1:6701", "tm web --bg --host 127.0.0.1 --port 6701 --no-open"),
        ("http://desktop:6702", "tm web --bg --host desktop --port 6702 --expose --no-open"),
        ("http://[::1]:6703", "tm web --bg --host ::1 --port 6703 --no-open"),
    ],
)
def test_a_restart_serves_where_the_stopped_server_did(url: str, restart: str) -> None:
    root = Path("/estate")
    assert web_restart_command(url, root) == f"{restart} -C {root}"


def test_a_web_record_names_a_server_only_while_its_process_is_the_one_that_wrote_it(
    tmp_path: Path,
) -> None:
    (tmp_path / ".taskmanager").mkdir()
    assert live_web_record(tmp_path) is None
    child = subprocess.run([sys.executable, "-c", ""], check=True)
    assert child.returncode == 0
    write_web_record(tmp_path, 2**22 + 1, None)
    assert live_web_record(tmp_path) is None
    write_web_record(tmp_path, os.getpid(), "not-its-start")
    assert live_web_record(tmp_path) is None
    write_web_record(tmp_path, os.getpid(), process_start(os.getpid()))
    live = live_web_record(tmp_path)
    assert live is not None and live["pid"] == os.getpid()
