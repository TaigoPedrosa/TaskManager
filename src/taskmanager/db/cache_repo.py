import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from typing import NamedTuple

from taskmanager.core.models import GateRun
from taskmanager.db.cache_schema import DROP_VERIFY_RUNS_SQL, GATE_BASELINES_TESTS_RAN_SQL
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.schema import GATE_RUNS_SQL, VERIFY_PASSES_SQL
from taskmanager.db.utils import parse_db_datetime, to_db_timestamp

BASELINES_READ = 50


def _command_hash(command: str) -> str:
    return hashlib.sha256(command.encode("utf-8")).hexdigest()


class GateTimes(NamedTuple):
    seconds: float
    tests_ran: int
    slowest: list[tuple[str, float]]


class CacheRepository:
    """Results worth reusing across commands: gate baselines per target sha, condition exit
    codes, rows passed per tree, and the times of gate runs. Every write commits at once;
    nothing here joins a `state.db` transaction."""

    def __init__(self, db_mgr: DatabaseManager) -> None:
        self.db = db_mgr
        self._baselines_counted = False
        self._runs_dropped = False

    def _count_baselines(self, conn: sqlite3.Connection) -> None:
        """Gives a `gate_baselines` table made before baselines kept their test count the
        column. The write lock is taken before the read, so two processes never both add it."""
        if self._baselines_counted:
            return
        conn.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(gate_baselines)")}
        if "tests_ran" not in columns:
            conn.execute(GATE_BASELINES_TESTS_RAN_SQL)
        conn.commit()
        self._baselines_counted = True

    def get_baseline(self, repo: str, sha: str, template_hash: str) -> GateRun | None:
        """The stored run at `sha`; its `tests_ran` is None for a row stored before baselines
        kept their count, and a count of 0 carries the `no_tests` a run would."""
        with self.db.get_cache_connection() as conn:
            self._count_baselines(conn)
            row = conn.execute(
                "SELECT exit_code, failing_json, tail, tests_ran FROM gate_baselines "
                "WHERE repo = ? AND target_sha = ? AND template_hash = ?",
                (repo, sha, template_hash),
            ).fetchone()
        if row is None:
            return None
        failing = None if row[1] is None else frozenset(json.loads(row[1]))
        return GateRun(
            exit_code=row[0],
            failing=failing,
            tail=row[2],
            no_tests="its stored run counted 0 tests" if row[3] == 0 else None,
            tests_ran=row[3],
        )

    def baselines(self, repo: str, template_hash: str) -> list[tuple[str, int | None]]:
        """The commit and test count of each stored baseline of the gate, newest first, at most
        `BASELINES_READ`."""
        with self.db.get_cache_connection() as conn:
            self._count_baselines(conn)
            rows = conn.execute(
                "SELECT target_sha, tests_ran FROM gate_baselines "
                "WHERE repo = ? AND template_hash = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (repo, template_hash, BASELINES_READ),
            ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def put_baseline(self, repo: str, sha: str, template_hash: str, run: GateRun) -> None:
        failing = None if run.failing is None else json.dumps(sorted(run.failing))
        with self.db.get_cache_connection() as conn:
            self._count_baselines(conn)
            conn.execute(
                """
                INSERT INTO gate_baselines (repo, target_sha, template_hash, exit_code,
                    failing_json, tail, created_at, tests_ran)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, target_sha, template_hash) DO UPDATE SET
                    exit_code = excluded.exit_code,
                    failing_json = excluded.failing_json,
                    tail = excluded.tail,
                    created_at = excluded.created_at,
                    tests_ran = excluded.tests_ran
                """,
                (
                    repo,
                    sha,
                    template_hash,
                    run.exit_code,
                    failing,
                    run.tail,
                    to_db_timestamp(None),
                    run.tests_ran,
                ),
            )
            conn.commit()

    def _drop_verify_runs(self, conn: sqlite3.Connection) -> None:
        """Drops the commit-keyed `verify_runs` a cache.db made before passes were keyed by
        tree still holds."""
        if self._runs_dropped:
            return
        conn.execute(DROP_VERIFY_RUNS_SQL)
        conn.commit()
        self._runs_dropped = True

    def get_verify_pass(self, repo: str, tree_sha: str, row_key: str) -> float | None:
        """The seconds the row last took when it passed on this tree; None when it has not."""
        with self.db.get_cache_connection() as conn:
            self._drop_verify_runs(conn)
            conn.execute(VERIFY_PASSES_SQL)
            row = conn.execute(
                "SELECT seconds FROM verify_passes WHERE repo = ? AND tree_sha = ? AND row_key = ?",
                (repo, tree_sha, row_key),
            ).fetchone()
        return None if row is None else float(row[0])

    def put_verify_pass(self, repo: str, tree_sha: str, row_key: str, seconds: float) -> None:
        with self.db.get_cache_connection() as conn:
            self._drop_verify_runs(conn)
            conn.execute(VERIFY_PASSES_SQL)
            conn.execute(
                "INSERT INTO verify_passes (repo, tree_sha, row_key, seconds) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(repo, tree_sha, row_key) DO UPDATE SET seconds = excluded.seconds",
                (repo, tree_sha, row_key, seconds),
            )
            conn.commit()

    def put_gate_run(
        self,
        repo: str,
        tree_sha: str,
        template_hash: str,
        which: str,
        run: GateRun,
        slowest: list[tuple[str, float]],
    ) -> None:
        """Records a gate run's times, the latest per (repo, tree, gate, which) kept."""
        with self.db.get_cache_connection() as conn:
            conn.execute(GATE_RUNS_SQL)
            conn.execute(
                """
                INSERT INTO gate_runs (repo, tree_sha, template_hash, which, exit_code, seconds,
                    tests_ran, slowest_json, ran_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, tree_sha, template_hash, which) DO UPDATE SET
                    exit_code = excluded.exit_code,
                    seconds = excluded.seconds,
                    tests_ran = excluded.tests_ran,
                    slowest_json = excluded.slowest_json,
                    ran_at = excluded.ran_at
                """,
                (
                    repo,
                    tree_sha,
                    template_hash,
                    which,
                    run.exit_code,
                    run.seconds,
                    len(run.cases),
                    json.dumps(slowest),
                    to_db_timestamp(None),
                ),
            )
            conn.commit()

    def latest_green_tip(self, repo: str, template_hash: str) -> GateTimes | None:
        with self.db.get_cache_connection() as conn:
            conn.execute(GATE_RUNS_SQL)
            row = conn.execute(
                "SELECT seconds, tests_ran, slowest_json FROM gate_runs "
                "WHERE repo = ? AND template_hash = ? AND which = 'tip' AND exit_code = 0 "
                "ORDER BY ran_at DESC, rowid DESC LIMIT 1",
                (repo, template_hash),
            ).fetchone()
        if row is None:
            return None
        return GateTimes(float(row[0]), int(row[1]), [(i, float(s)) for i, s in json.loads(row[2])])

    def get_condition(self, node_id: str, idx: int, command: str, max_age: int) -> int | None:
        """The exit code last recorded for this condition, while it is at most `max_age` seconds
        old and was recorded for the same command; None otherwise."""
        with self.db.get_cache_connection() as conn:
            row = conn.execute(
                "SELECT exit_code, checked_at FROM condition_results "
                "WHERE node_id = ? AND idx = ? AND command_hash = ?",
                (node_id, idx, _command_hash(command)),
            ).fetchone()
        if row is None:
            return None
        age = (datetime.now(tz=UTC) - parse_db_datetime(row[1])).total_seconds()
        return int(row[0]) if age <= max_age else None

    def all_conditions(self, max_age: int) -> dict[tuple[str, int], tuple[str, int]]:
        """Every condition result fresh within `max_age` seconds, keyed by `(node_id, idx)` to
        its command hash and exit code: one read for a whole snapshot in place of a
        `get_condition` per condition. A caller compares the hash against the condition it
        holds, so a changed command reads as no result, exactly as `get_condition` does."""
        now = datetime.now(tz=UTC)
        with self.db.get_cache_connection() as conn:
            rows = conn.execute(
                "SELECT node_id, idx, command_hash, exit_code, checked_at FROM condition_results"
            ).fetchall()
        return {
            (node_id, idx): (command_hash, exit_code)
            for node_id, idx, command_hash, exit_code, checked_at in rows
            if (now - parse_db_datetime(checked_at)).total_seconds() <= max_age
        }

    def condition_checked_at(self) -> dict[tuple[str, int], tuple[str, datetime]]:
        """Every condition result, fresh or not, keyed by `(node_id, idx)` to its command hash and
        when it was recorded."""
        with self.db.get_cache_connection() as conn:
            rows = conn.execute(
                "SELECT node_id, idx, command_hash, checked_at FROM condition_results"
            ).fetchall()
        return {(n, i): (h, parse_db_datetime(at)) for n, i, h, at in rows}

    def put_condition(self, node_id: str, idx: int, command: str, exit_code: int) -> None:
        self.swap_condition(node_id, idx, command, exit_code)

    def swap_condition(
        self, node_id: str, idx: int, command: str, exit_code: int
    ) -> tuple[str, int] | None:
        """Stores the result and returns the command hash and exit code it replaced, expired or
        not. The read and the write share one write lock, so of two runners storing the same
        condition only the first sees the result the other is about to replace."""
        with self.db.get_cache_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT command_hash, exit_code FROM condition_results "
                    "WHERE node_id = ? AND idx = ?",
                    (node_id, idx),
                ).fetchone()
                conn.execute(
                    """
                    INSERT INTO condition_results (node_id, idx, command_hash, exit_code, checked_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(node_id, idx) DO UPDATE SET
                        command_hash = excluded.command_hash,
                        exit_code = excluded.exit_code,
                        checked_at = excluded.checked_at
                    """,
                    (node_id, idx, _command_hash(command), exit_code, to_db_timestamp(None)),
                )
            except BaseException:
                conn.rollback()
                raise
            conn.commit()
        return None if row is None else (row[0], int(row[1]))
