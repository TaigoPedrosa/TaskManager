"""`tm db migrate` waits for a land or sync job whose runner still runs, since a job whose estate
changes schema mid-step stops without recording where it got to."""

import hashlib
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from support.schemas import migrated_through_every_step
from test_state_migration import copy_of

from taskmanager.cli.main import main
from taskmanager.core.models import Job
from taskmanager.core.status import JobKind
from taskmanager.db import utils as db_utils
from taskmanager.db.schema import STATE_MIGRATIONS
from taskmanager.db.state_registry import steps
from taskmanager.db.utils import PS_TIMEOUT_SECONDS, job_process_alive
from taskmanager.engine.archive import archive_path
from taskmanager.engine.claims.core import _stop_process

_FIXTURE = Path(__file__).parent.parent / "fixtures" / "state_v1.sql"
NODES = ("N1", "N2")
CONFIG = "# Routed by hand\nmodels:\n    default: claude-sonnet-5-5\n"
WAITS = (
    ", and a job whose estate changes schema mid-step stops without recording where it got to. "
    "Run `tm db migrate` again once"
)


def schema_10_estate(root: Path, db_file: Path | None = None) -> Path:
    """`state.db`, or `db_file`, at schema 10 holding `NODES`, beside a `config.yaml`."""
    tm_dir = root / ".taskmanager"
    copy_of("schema-10-two-tasks", _write_schema_10, tm_dir)
    state_db = tm_dir / "state.db"
    if db_file is not None:
        shutil.move(state_db, db_file)
        return db_file
    return state_db


def _write_schema_10(tm_dir: Path) -> None:
    tm_dir.mkdir(parents=True)
    state_db = tm_dir / "state.db"
    conn = sqlite3.connect(state_db)
    try:
        conn.executescript(_FIXTURE.read_text(encoding="utf-8"))
        for node_id in NODES:
            conn.execute(
                "INSERT INTO nodes (id, kind, title) VALUES (?, 'task', ?)", (node_id,) * 2
            )
        for version in range(2, 10):
            script = STATE_MIGRATIONS[version]
            assert isinstance(script, str)
            conn.executescript(script)
        rewrite = STATE_MIGRATIONS[10]
        assert callable(rewrite)
        rewrite(conn)
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
    finally:
        conn.close()
    (tm_dir / "config.yaml").write_text(CONFIG, encoding="utf-8")


def hold(
    db_file: Path,
    job_id: str,
    node_id: str,
    pid: int | None,
    *,
    kind: str = "land",
    state: str = "running",
    ttl: int | None = 300,
    beat: datetime | None = None,
) -> None:
    """A job row on `node_id`, and the lease its runner heartbeats."""
    beat = beat or datetime.now(tz=UTC)
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "INSERT INTO leases (task_id, agent_id, session_id, branch_name, last_heartbeat, "
            "ttl_seconds, action, token) VALUES (?, 'lander', 's1', ?, ?, ?, 'merge', ?)",
            (node_id, f"tm/{node_id}", beat.isoformat(), ttl, f"tok-{node_id}"),
        )
        conn.execute(
            "INSERT INTO jobs (id, kind, node_id, repo, target, state, pid, heartbeat) "
            "VALUES (?, ?, ?, 'core', 'main', ?, ?, ?)",
            (job_id, kind, node_id, state, pid, beat.isoformat()),
        )
        conn.commit()
    finally:
        conn.close()


@contextmanager
def runner_of(job_id: str) -> Iterator[subprocess.Popen[bytes]]:
    """A child whose command line reads as job `job_id`'s runner, blocked on its stdin until the
    block ends, in its own process group as `tm` starts a runner."""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
            "taskmanager.engine.merge",
            "run",
            job_id,
        ],
        stdin=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield child
    finally:
        end(child)


def end(child: subprocess.Popen[bytes]) -> None:
    assert child.stdin is not None
    if not child.stdin.closed:
        child.stdin.close()
    child.wait(timeout=30)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def tm_migrate(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> tuple[int | str | None, str]:
    monkeypatch.setattr(sys, "argv", ["tm", "db", "migrate", "-C", str(root)])
    capsys.readouterr()
    with pytest.raises(SystemExit) as exited:
        main()
    out, err = capsys.readouterr()
    code = exited.value.code
    said, silent = (out, err) if code == 0 else (err, out)
    assert silent == ""
    return code, " ".join(said.split())


def migrated(root: Path, db: str = "state.db") -> str:
    backup = root / ".taskmanager" / f"{db}.schema10.bak"
    took = " ".join(f"{db} took the state step {s.name}" for s in steps())
    return f"Migrated {db} from schema 10; the copy from before is {backup} {took}"


def user_version(db_file: Path) -> int:
    conn = sqlite3.connect(db_file)
    try:
        version: int = conn.execute("PRAGMA user_version").fetchone()[0]
        return version
    finally:
        conn.close()


def test_a_running_job_refuses_the_migration_with_nothing_written_until_its_runner_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = schema_10_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    with runner_of("J1") as child:
        hold(state_db, "J1", "N1", child.pid)
        db_before, config_before = sha256(state_db), sha256(config)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

        assert code == 1
        assert out == (
            f"state.db was not migrated: job J1 (land of N1, pid {child.pid}) is still running"
            f"{WAITS} it ends"
        )
        assert sha256(state_db) == db_before
        assert sha256(config) == config_before
        assert not (tmp_path / ".taskmanager" / "state.db.schema10.bak").exists()

        end(child)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 0
    assert out == (
        f"{migrated(tmp_path)} Kept the lease of N1 (lander): its step closes with this tm"
    )
    assert migrated_through_every_step(state_db)


def test_two_running_jobs_are_each_named_in_the_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = schema_10_estate(tmp_path)
    with runner_of("J1") as first, runner_of("J2") as second:
        # Written out of id order, which the refusal names them in.
        hold(state_db, "J2", "N2", second.pid, kind="sync")
        hold(state_db, "J1", "N1", first.pid)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert out == (
        f"state.db was not migrated: jobs J1 (land of N1, pid {first.pid}), "
        f"J2 (sync of N2, pid {second.pid}) are still running{WAITS} they end"
    )
    assert user_version(state_db) == 10


def test_a_running_job_whose_runner_has_not_recorded_its_pid_holds_the_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = schema_10_estate(tmp_path)
    hold(state_db, "J1", "N1", None)

    code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert out == (
        "state.db was not migrated: job J1 (land of N1, pid not yet recorded) is still running"
        f"{WAITS} it ends"
    )
    assert user_version(state_db) == 10


def test_a_refused_migration_leaves_the_after_land_hook_in_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    state_db = schema_10_estate(tmp_path)
    config = tmp_path / ".taskmanager" / "config.yaml"
    config.write_text(CONFIG + "repos:\n    .:\n        after_land: echo done\n")
    before = config.read_text()
    hold(state_db, "J1", "N1", None)

    code, _ = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert config.read_text() == before
    assert not config.with_name("config.yaml.bak").exists()


def _ps_unanswered(monkeypatch: pytest.MonkeyPatch) -> None:
    """`ps` that would never answer: it raises at its bound rather than letting time pass, and
    fails the test if it is run without one."""

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("timeout") == PS_TIMEOUT_SECONDS, f"{cmd} ran with no bound"
        raise subprocess.TimeoutExpired(cmd, PS_TIMEOUT_SECONDS)

    monkeypatch.setattr(db_utils.subprocess, "run", run)


def _ps_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "no-ps"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))


@pytest.mark.parametrize("ps", ["missing", "unanswered"])
def test_a_running_job_whose_runner_ps_cannot_read_holds_the_migration(
    ps: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_db = schema_10_estate(tmp_path)
    with runner_of("J1") as child:
        hold(state_db, "J1", "N1", child.pid)
        db_before = sha256(state_db)
        if ps == "missing":
            _ps_missing(tmp_path, monkeypatch)
        else:
            _ps_unanswered(monkeypatch)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 1
    assert out == (
        f"state.db was not migrated: job J1 (land of N1, pid {child.pid}) is still running"
        f"{WAITS} it ends"
    )
    assert sha256(state_db) == db_before
    assert not (tmp_path / ".taskmanager" / "state.db.schema10.bak").exists()


def _dead_pid() -> int:
    with runner_of("J1") as child:
        pass
    return child.pid


@pytest.mark.parametrize(
    ("case", "kept"),
    [
        ("another command line", "Kept the lease of N1 (lander): its step closes with this tm"),
        ("dead pid", "Kept the lease of N1 (lander): its step closes with this tm"),
        ("lapsed lease", ""),
        ("parked", "Kept the lease of N1 (lander): its step closes with this tm"),
    ],
)
def test_a_job_row_whose_runner_cannot_be_mid_step_does_not_hold_the_migration(
    case: str,
    kept: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    state_db = schema_10_estate(tmp_path)
    with ExitStack() as stack:
        live = stack.enter_context(runner_of("J1")).pid
        if case == "another command line":
            hold(state_db, "J1", "N1", os.getpid())
        elif case == "dead pid":
            hold(state_db, "J1", "N1", _dead_pid())
        elif case == "lapsed lease":
            hold(state_db, "J1", "N1", live, beat=datetime.now(tz=UTC) - timedelta(hours=1))
        else:
            past = datetime.now(tz=UTC) - timedelta(days=1)
            hold(state_db, "J1", "N1", live, state="needs_agent", ttl=None, beat=past)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 0
    assert out == f"{migrated(tmp_path)} {kept}".strip()
    assert migrated_through_every_step(state_db)


def test_a_running_job_in_archive_db_does_not_hold_its_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    archive = schema_10_estate(tmp_path, archive_path(tmp_path))
    schema_10_estate(tmp_path)
    with runner_of("J1") as child:
        hold(archive, "J1", "N1", child.pid)

        code, out = tm_migrate(tmp_path, monkeypatch, capsys)

    assert code == 0
    assert out == f"{migrated(tmp_path)} {migrated(tmp_path, 'archive.db')}"
    assert migrated_through_every_step(archive)


def test_job_process_alive_matches_the_runner_of_that_job_only() -> None:
    with runner_of("J1") as child:
        assert job_process_alive("J1", child.pid)
        assert not job_process_alive("J2", child.pid)
    assert not job_process_alive("J1", child.pid)
    assert not job_process_alive("J1", os.getpid())


def _job(job_id: str, pid: int) -> Job:
    return Job(id=job_id, kind=JobKind.MERGE, node_id="N1", repo="core", target="main", pid=pid)


def test_stopping_a_job_signals_its_runner_and_spares_a_pid_running_anything_else() -> None:
    with runner_of("J1") as runner, runner_of("J2") as other:
        _stop_process(_job("J1", runner.pid))
        _stop_process(_job("J1", other.pid))

        assert runner.wait(timeout=30) == -signal.SIGTERM
        assert other.poll() is None


@pytest.mark.parametrize("ps", ["missing", "unanswered"])
def test_stopping_a_job_whose_runner_ps_cannot_read_spares_it(
    ps: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with runner_of("J1") as runner:
        if ps == "missing":
            _ps_missing(tmp_path, monkeypatch)
        else:
            _ps_unanswered(monkeypatch)

        _stop_process(_job("J1", runner.pid))

        assert runner.poll() is None
