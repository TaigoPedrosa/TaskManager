import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from lifecycle_estate import add, make_estate, unsynced  # noqa: F401
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app, main
from taskmanager.core.status import Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.engine.config import ConfigStore

pytestmark = pytest.mark.usefixtures("unsynced")


def busy_timeout(db: DatabaseManager) -> int:
    with db.get_state_connection() as conn:
        return int(conn.execute("PRAGMA busy_timeout").fetchone()[0])


@contextmanager
def write_lock(root: Path) -> Iterator[None]:
    holder = sqlite3.connect(root / ".taskmanager" / "state.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_every_state_connection_waits_the_configured_busy_timeout(tmp_path: Path) -> None:
    root = make_estate(tmp_path).nodes.db.dir.parent

    assert busy_timeout(closed_with_test(DatabaseManager(root / ".taskmanager"))) == 60000
    ConfigStore(root).set("db.busy_timeout", "45")
    fresh = closed_with_test(DatabaseManager(root / ".taskmanager"))
    assert busy_timeout(fresh) == 45000
    plain = fresh._plain_connection()
    assert plain.execute("PRAGMA busy_timeout").fetchone()[0] == 45000
    plain.close()


def test_a_stored_config_that_does_not_read_leaves_the_default_wait(tmp_path: Path) -> None:
    root = make_estate(tmp_path).nodes.db.dir.parent
    (root / ".taskmanager" / "config.yaml").write_text("db:\n  busy_timeout: -1\n")

    assert closed_with_test(DatabaseManager(root / ".taskmanager")).busy_timeout == 60


def test_a_command_that_times_out_on_the_write_lock_exits_75_with_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    claims = make_estate(tmp_path)
    root = claims.nodes.db.dir.parent
    add(claims, "T1")
    ConfigStore(root).set("db.busy_timeout", "0")
    argv = ["tm", "task", "start", "T1", "--agent", "a", "--session", "s", "-C", str(root)]
    monkeypatch.setattr(sys, "argv", argv)

    with write_lock(root), pytest.raises(SystemExit) as exited:
        main()

    err = capfd.readouterr().err
    assert exited.value.code == 75
    assert err.count("\n") == 1
    assert "state.db" in err and "task start" in err and "db.busy_timeout" in err
    assert "Traceback" not in err


def test_an_operational_error_that_is_not_a_lock_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> None:
        raise sqlite3.OperationalError("no such table: nodes")

    monkeypatch.setattr("taskmanager.cli.main.app", broken)

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        main()


def test_a_claim_refused_busy_writes_nothing(tmp_path: Path) -> None:
    claims = make_estate(tmp_path)
    root = claims.nodes.db.dir.parent
    add(claims, "T1")
    ConfigStore(root).set("db.busy_timeout", "0")
    before = claims.nodes.get_node("T1")
    assert before is not None

    with write_lock(root):
        runner = CliRunner()
        done = runner.invoke(
            app, ["task", "start", "T1", "--agent", "a", "--session", "s", "-C", str(root)]
        )

    assert isinstance(done.exception, sqlite3.OperationalError)
    assert "database is locked" in str(done.exception)
    with closed_with_test(DatabaseManager(root / ".taskmanager")).get_state_connection() as after:
        leases = after.execute("SELECT count(*) FROM leases").fetchone()[0]
        jobs = after.execute("SELECT count(*) FROM jobs").fetchone()[0]
        node = after.execute("SELECT status FROM nodes WHERE id = 'T1'").fetchone()
    assert leases == 0 and jobs == 0
    assert node[0] == Status.READY == before.status
