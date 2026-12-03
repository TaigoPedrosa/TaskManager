"""`tm db migrate` run while steps hold their leases keeps each lease whole, and the step in flight
closes after it with the agent and token it claimed with."""

import json
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result

from taskmanager.cli.main import main
from taskmanager.db.schema import STATE_SCHEMA_VERSION
from taskmanager.engine.archive import archive_path

from .test_investigate_upgrade import core_repo, downgrade_to_schema_10, ok, rows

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


@pytest.fixture
def claimed(tmp_path: Path) -> tuple[Path, str]:
    """An estate whose task `TASK` is claimed for implement by `agent-a`, with the claim's token."""
    core_repo(tmp_path)
    ok(tmp_path, "init")
    ok(tmp_path, "config", "set", "repos.core.gates.main.command", "true")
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
    (tmp_path / "S1.json").write_text(json.dumps(doc), encoding="utf-8")
    ok(tmp_path, "import", "--file", str(tmp_path / "S1.json"))
    for node_id in (TASK, PARKED):
        ok(tmp_path, "task", "update", node_id, "--repo", "core")
    claim = ok(
        tmp_path,
        "task",
        "start",
        TASK,
        "--agent",
        "agent-a",
        "--session",
        "sess-1",
        "--worktree-dir",
        str(tmp_path / "wt"),
        "--harness",
        "claude-code",
        "--json",
    )
    return tmp_path, json.loads(claim.stdout)["token"]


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


def test_tm_db_migrate_keeps_every_column_of_a_live_and_a_parked_lease(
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
                (datetime.now(tz=UTC) - timedelta(days=2)).isoformat(),
                (datetime.now(tz=UTC) - timedelta(days=1)).isoformat(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    columns, before = leases(state_db)
    assert columns == LEASE_COLUMNS.split(", ")
    assert [row[0] for row in before] == [TASK, PARKED]
    assert before[0][8] is not None and before[1][8] is None

    migrated = ok(root, "db", "migrate")

    assert rows(state_db, "PRAGMA user_version") == [(STATE_SCHEMA_VERSION,)]
    assert said(migrated) == (
        f"{migrated_line(root)} Kept the leases of {TASK} (agent-a), {PARKED} (lander): their "
        "steps close with this tm"
    )
    assert leases(state_db) == (columns, before)


def process_start(pid: int) -> str:
    # Field 22 of /proc/<pid>/stat, counted after the parenthesised command name.
    return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[19]


@pytest.fixture
def server() -> Iterator[subprocess.Popen[bytes]]:
    """A live child standing in for a `tm web` server, blocked on its stdin until teardown."""
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    try:
        yield child
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=30)


def write_web_record(
    root: Path, pid: int, started: str | None, url: str = "http://127.0.0.1:6701"
) -> None:
    (root / ".taskmanager" / "web.json").write_text(
        json.dumps({"pid": pid, "url": url, "started": started}), encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("url", "restart"),
    [
        ("http://127.0.0.1:6701", "tm web --bg --host 127.0.0.1 --port 6701 --no-open"),
        ("http://desktop:6702", "tm web --bg --host desktop --port 6702 --expose --no-open"),
        ("http://[::1]:6703", "tm web --bg --host ::1 --port 6703 --no-open"),
    ],
)
def test_tm_db_migrate_names_a_live_web_server_after_the_kept_lease_and_before_the_archive(
    url: str, restart: str, claimed: tuple[Path, str], server: subprocess.Popen[bytes]
) -> None:
    root, _ = claimed
    state_db = root / ".taskmanager" / "state.db"
    downgrade_to_schema_10(state_db)
    shutil.copyfile(state_db, archive_path(root))
    write_web_record(root, server.pid, process_start(server.pid), url)

    migrated = ok(root, "db", "migrate")

    archive_backup = root / ".taskmanager" / "archive.db.schema10.bak"
    assert said(migrated) == (
        f"{migrated_line(root)} "
        f"Kept the lease of {TASK} (agent-a): its step closes with this tm "
        f"tm web (pid {server.pid}) may still run the code it started with: `tm web stop -C {root}`, "
        f"then `{restart} -C {root}` "
        f"Migrated archive.db from schema 10 to {STATE_SCHEMA_VERSION}; the schema-10 copy is "
        f"{archive_backup}"
    )


@pytest.mark.parametrize("record", ["none", "dead"])
def test_tm_db_migrate_names_no_web_server_without_a_live_record(
    record: str, claimed: tuple[Path, str]
) -> None:
    root, _ = claimed
    downgrade_to_schema_10(root / ".taskmanager" / "state.db")
    if record == "dead":
        child = subprocess.Popen([sys.executable, "-c", ""])
        assert child.wait(timeout=30) == 0
        write_web_record(root, child.pid, None)

    migrated = ok(root, "db", "migrate")

    assert said(migrated) == (
        f"{migrated_line(root)} Kept the lease of {TASK} (agent-a): its step closes with this tm"
    )
