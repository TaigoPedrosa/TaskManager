import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Generator, Iterable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Literal

import sqlite_vec  # type: ignore[import-untyped]

import taskmanager
from taskmanager.db.schema import (
    CACHE_SCHEMA_SQL,
    LEDGER_SCHEMA_SQL,
    NODE_REV_TRIGGERS_SQL,
    SCHEMA_VERSION,
    STATE_MIGRATIONS,
    STATE_SCHEMA_SQL,
    STATE_SCHEMA_VERSION,
    vec_nodes_sql,
)
from taskmanager.db.utils import job_process_alive, lease_alive, parse_db_datetime

DB_BUSY_TIMEOUT = 60
PATIENT_TRY = 1
PATIENT_PAUSE = 1.0
_LOG = logging.getLogger(__name__)
_SQLITE_HEADER = b"SQLite format 3\x00"
# The database files a pre-lifecycle tm kept; an archive moves each with its WAL and shared memory.
_LEGACY_FILES = ("spec.db", "runtime.db", "ledger.db")
# Written as plain text where a pre-lifecycle tm looks for its databases, so it fails with "file is
# not a database" instead of silently creating an empty estate beside this one. `ledger.db` is
# tombstoned too: a pre-lifecycle `tm audit list` opens it directly by that name, and this estate's
# own ledger lives at `audit.db` instead.
_TOMBSTONES = ("spec.db", "runtime.db", "ledger.db")

PRE_LIFECYCLE_MESSAGE = (
    "this directory holds a pre-lifecycle estate: the owner moves it with `tm init --archive` to "
    "`.taskmanager/archive-<timestamp>/` and re-imports the ongoing work; stop and report"
)


class PreLifecycleEstate(Exception):
    def __init__(self) -> None:
        super().__init__(PRE_LIFECYCLE_MESSAGE)


class StateSchemaTooNew(Exception):
    """`running` says this process opened the estate at its own schema before it moved on, so
    the installed tm is the newer one and a restart, not an upgrade, is the fix."""

    def __init__(self, found: int, running: bool = False) -> None:
        super().__init__(
            f"state.db moved to schema {found} after this tm process opened it at schema "
            f"{STATE_SCHEMA_VERSION}: restart it with the installed tm"
            if running
            else f"state.db is schema {found}, newer than this tm ({STATE_SCHEMA_VERSION}): "
            "upgrade tm"
        )


# The state-schema databases this process opened at `STATE_SCHEMA_VERSION`, by resolved path, so
# one that opened estate A still reads a newer estate B it never opened as "upgrade tm".
_OPENED: set[Path] = set()


class PatienceEnded(Exception):
    """A patient thread's caller no longer wanted the wait; raised from the busy error."""


# Set by `stop_waiting()` and never cleared: a process whose runner was told to stop has no wait
# left to honour.
_STOP = threading.Event()
_PATIENCE = threading.local()


def stop_waiting() -> None:
    _STOP.set()


def _waits() -> list[tuple[Callable[[], bool], Callable[[float], None]]]:
    waits: list[tuple[Callable[[], bool], Callable[[float], None]]] | None = getattr(
        _PATIENCE, "waits", None
    )
    if waits is None:
        waits = _PATIENCE.waits = []
    return waits


@contextmanager
def patient(
    keep_waiting: Callable[[], bool], pause: Callable[[float], None] = time.sleep
) -> Generator[None]:
    """Makes this thread's refused writes retry, one `PATIENT_TRY` at a time, while
    `keep_waiting()` says the wait is still wanted."""
    waits = _waits()
    waits.append((keep_waiting, pause))
    try:
        yield
    finally:
        waits.pop()


def _is_busy(error: sqlite3.OperationalError) -> bool:
    code = getattr(error, "sqlite_errorcode", None)
    return code is not None and code & 0xFF == sqlite3.SQLITE_BUSY


class PatientConnection(sqlite3.Connection):
    """A connection whose writes a patient thread retries instead of failing busy."""

    def __init__(self, database: str | Path, *args: Any, **kwargs: Any) -> None:
        super().__init__(database, *args, **kwargs)
        self.file_name = Path(database).name
        self._base_ms = int(kwargs.get("timeout", 5.0) * 1000)
        self._applied_ms = self._base_ms

    def _apply_wait(self) -> None:
        if not _waits():
            wanted = self._base_ms
        else:
            wanted = 0 if _STOP.is_set() else int(PATIENT_TRY * 1000)
        if wanted != self._applied_ms:
            super().execute(f"PRAGMA busy_timeout = {wanted}")
            self._applied_ms = wanted

    def _attempt(self, call: Callable[[], sqlite3.Cursor]) -> sqlite3.Cursor:
        logged = False
        while True:
            self._apply_wait()
            was_in_transaction = self.in_transaction
            try:
                return call()
            except sqlite3.OperationalError as error:
                waits = _waits()
                if (
                    was_in_transaction
                    or not _is_busy(error)
                    or not waits
                    or getattr(_PATIENCE, "suspended", False)
                ):
                    raise
                if _STOP.is_set():
                    # A cleanup write that meets the lock after the stop must not surface as a
                    # raw busy error over the exception the runner is already unwinding.
                    raise PatienceEnded from error
                keep_waiting, pause = waits[-1]
                if self.in_transaction:
                    self.rollback()
                if not logged:
                    _LOG.warning("waiting for the write lock on %s", self.file_name)
                    logged = True
                if not self._still_wanted(keep_waiting):
                    stop_waiting()
                    raise PatienceEnded from error
                pause(PATIENT_PAUSE)

    @staticmethod
    def _still_wanted(keep_waiting: Callable[[], bool]) -> bool:
        _PATIENCE.suspended = True
        try:
            return keep_waiting()
        except sqlite3.OperationalError as error:
            if _is_busy(error):
                return True
            raise
        finally:
            _PATIENCE.suspended = False

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        return self._attempt(lambda: super(PatientConnection, self).execute(sql, parameters))

    def executemany(self, sql: str, parameters: Iterable[Any], /) -> sqlite3.Cursor:
        rows = list(parameters)
        return self._attempt(lambda: super(PatientConnection, self).executemany(sql, rows))


class StateConnection(PatientConnection):
    """A connection to a database at the state schema that refuses to commit a transaction once
    the database has moved past this tm's schema. A write that began before the move is refused
    by SQLite itself (its WAL snapshot is stale); one that began after it lands here."""

    def __init__(self, database: str | Path, *args: Any, **kwargs: Any) -> None:
        super().__init__(database, *args, **kwargs)
        self.path = Path(database).resolve()

    def commit(self) -> None:
        if self.in_transaction:
            try:
                check_state_schema(self)
            except BaseException:
                self.rollback()
                raise
        super().commit()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        # sqlite3's own __exit__ commits in C, past any override of commit().
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False


def check_state_schema(conn: sqlite3.Connection) -> None:
    """Raises `StateSchemaTooNew` when the database `conn` reads has moved past this tm."""
    found: int = conn.execute("PRAGMA user_version").fetchone()[0]
    if found > STATE_SCHEMA_VERSION:
        raise StateSchemaTooNew(
            found, running=isinstance(conn, StateConnection) and conn.path in _OPENED
        )


class StateNotInitialized(Exception):
    def __init__(self, state_db: Path) -> None:
        super().__init__(f"{state_db} holds no estate: run `tm init` first")


class JobsRunning(Exception):
    def __init__(self, jobs: list[str]) -> None:
        named, verb, ends = (
            (f"job {jobs[0]}", "is", "it ends")
            if len(jobs) == 1
            else (f"jobs {', '.join(jobs)}", "are", "they end")
        )
        super().__init__(
            f"state.db was not migrated: {named} {verb} still running, and a job whose estate "
            "changes schema mid-step stops without recording where it got to. Run `tm db migrate` "
            f"again once {ends}"
        )


class StateSchemaTooOld(Exception):
    def __init__(self, found: int, backup: Path) -> None:
        super().__init__(
            f"state.db is schema {found}; run `tm db migrate`, which copies it to {backup} and "
            f"then migrates it to schema {STATE_SCHEMA_VERSION} keeping every lease, then run "
            "this command again"
        )


def _statements(script: str) -> list[str]:
    """A migration's own statements, in order, split by `sqlite3.complete_statement`
    (`sqlite3_complete()`), which reads a trigger body's own semicolons correctly rather than
    ending the statement at the first one."""
    statements = []
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if buf.strip() and sqlite3.complete_statement(buf):
            statements.append(buf)
            buf = ""
    assert not buf.strip(), f"incomplete statement left over: {buf!r}"
    return statements


def _live_leases(conn: sqlite3.Connection) -> list[str]:
    """Each lease still live, as `<node> (<agent>)`: a lapsed one holds nothing."""
    now = datetime.now(tz=UTC)
    return [
        f"{task_id} ({agent})"
        for task_id, agent, ttl, beat in conn.execute(
            "SELECT task_id, agent_id, ttl_seconds, last_heartbeat FROM leases ORDER BY task_id"
        )
        if lease_alive(ttl, parse_db_datetime(beat), now)
    ]


def _may_run(job_id: str, pid: int) -> bool:
    try:
        return job_process_alive(job_id, pid)
    except OSError:
        return True


def _running_jobs(conn: sqlite3.Connection) -> list[str]:
    """Each job whose runner may still be mid-step, as `<id> (<kind> of <node>, pid <pid>)`. A job
    holds while it is `running`, its node's lease is live, and its pid is not recorded yet or
    still runs it; a parked job is not `running`, and a dead runner leaves its lease to lapse. A
    pid `ps` cannot read holds too: its runner may be mid-step, and its lease lapses if not."""
    now = datetime.now(tz=UTC)
    held = []
    for job_id, kind, node_id, pid, ttl, beat in conn.execute(
        "SELECT jobs.id, jobs.kind, jobs.node_id, jobs.pid, leases.ttl_seconds, "
        "leases.last_heartbeat FROM jobs JOIN leases ON leases.task_id = jobs.node_id "
        "WHERE jobs.state = 'running' ORDER BY jobs.id"
    ):
        if not lease_alive(ttl, parse_db_datetime(beat), now):
            continue
        if pid is not None and not _may_run(job_id, pid):
            continue
        process = "pid not yet recorded" if pid is None else f"pid {pid}"
        held.append(f"{job_id} ({kind} of {node_id}, {process})")
    return held


def _is_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(len(_SQLITE_HEADER)) == _SQLITE_HEADER
    except OSError:
        return False


class DatabaseManager:
    def __init__(self, taskmanager_dir: Path) -> None:
        self.taskmanager_dir = taskmanager_dir
        self.dir = taskmanager_dir
        self.state_db = taskmanager_dir / "state.db"
        # Not "ledger.db": that name is tombstoned so a pre-lifecycle tm's `tm audit list`
        # fails loudly instead of reading this database as its own.
        self.ledger_db = taskmanager_dir / "audit.db"
        self.cache_db = taskmanager_dir / "cache.db"
        # One connection per database *per thread*, reused for that thread's lifetime rather
        # than reopened on every get_*_connection() call (reopening, with its extension load,
        # dominated web load time). Per thread because the web server runs its database routes
        # in a threadpool: one shared connection interleaves concurrent cursors, so a
        # fetchone() returns another request's row or None. Each connection sees every other
        # connection's commits through WAL, so this changes lifecycle only, not isolation.
        self._local = threading.local()
        # Every connection with the thread that owns it. The web server's worker threads retire
        # after a few idle seconds, and a retired thread's thread-local dict is only dropped when
        # the garbage collector gets to it, so its connection would hold the database's file
        # descriptors open indefinitely: one leaked set per retired thread, until the process
        # hit its fd limit and every new thread failed with "unable to open database file".
        # Closing the dead threads' connections before opening a new one keeps the open set
        # bounded by the threads alive at once.
        self._all_conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._all_conns_lock = threading.Lock()
        # One line per stored value the last `migrate_state` changed, as its steps report them.
        self.migrated: list[str] = []
        # Each `systemd-run` sequence the last `migrate_state` took out of a stored row, in
        # order. Recording the first as `run_wrapper` is its caller's, under the config's lock.
        self.wrappers: list[str] = []
        # (row name, seconds) for each stored row the last `migrate_state` took a `timeout` out
        # of; its caller raises `verify_timeout` with them, under the config's lock.
        self.row_timeouts: list[tuple[str, int]] = []
        self._busy_timeout: int | None = None

    @property
    def busy_timeout(self) -> int:
        """Seconds a connection waits for the write lock: `db.busy_timeout`, or its default while
        the stored config does not read, which is the state a migration starts from."""
        if self._busy_timeout is None:
            # Function-level: engine.config imports this module.
            from taskmanager.engine.config import ConfigError, ConfigStore

            try:
                value = ConfigStore(self.taskmanager_dir.parent).resolve("db.busy_timeout").value
            except ConfigError:
                value = DB_BUSY_TIMEOUT
            self._busy_timeout = int(value)
        return self._busy_timeout

    def _plain_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.state_db), timeout=self.busy_timeout)
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout * 1000};")
        return conn

    def is_pre_lifecycle(self) -> bool:
        return not self.state_db.exists() and _is_sqlite(self.taskmanager_dir / "spec.db")

    def _create_connection(self, db_path: Path, load_vec: bool = False) -> sqlite3.Connection:
        if self.is_pre_lifecycle():
            raise PreLifecycleEstate()
        self.taskmanager_dir.mkdir(parents=True, exist_ok=True)
        self._close_dead_threads_connections()
        # check_same_thread=False only so a dead thread's connection, and close(), can be closed
        # from whichever thread gets there; no connection is ever used by a thread other than
        # its own.
        is_state = db_path == self.state_db
        conn = sqlite3.connect(
            str(db_path),
            timeout=self.busy_timeout,
            check_same_thread=False,
            factory=StateConnection if is_state else PatientConnection,
        )
        if is_state:
            try:
                self._migrate_state(conn)
            except BaseException:
                conn.close()
                raise
            if conn.execute("PRAGMA user_version").fetchone()[0] == STATE_SCHEMA_VERSION:
                _OPENED.add(db_path.resolve())
        conn.execute("PRAGMA foreign_keys = ON;")
        # After any refusal above: turning WAL on rewrites the file's header even for a
        # database this call is about to refuse outright, and a refusal must leave it untouched.
        conn.execute("PRAGMA journal_mode = WAL;")
        if load_vec:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
        with self._all_conns_lock:
            self._all_conns.append((threading.current_thread(), conn))
        return conn

    def state_backup(self, schema: int) -> Path:
        # Named after the file, so migrating archive.db, which shares this schema, keeps its own.
        return self.state_db.with_name(f"{self.state_db.name}.schema{schema}.bak")

    def migrate_state(
        self, before_commit: Callable[[int], None] | None = None, *, jobs_hold: bool = True
    ) -> int | None:
        """Brings `state.db` to `STATE_SCHEMA_VERSION` and returns the schema it was at, or None
        when there was nothing to migrate. `before_commit` gets that schema once every step has
        run and before they commit, so whatever it raises leaves `state.db` where it was. With
        `jobs_hold`, a land or sync job still running refuses it with `JobsRunning`."""
        if self.is_pre_lifecycle():
            raise PreLifecycleEstate()
        if not self.state_db.exists():
            # Before connecting: sqlite3.connect creates the file it is pointed at.
            raise StateNotInitialized(self.state_db)
        self.migrated, self.wrappers, self.row_timeouts = [], [], []
        conn = self._plain_connection()
        try:
            return self._migrate_state(
                conn, migrate=True, before_commit=before_commit, jobs_hold=jobs_hold
            )
        finally:
            conn.close()

    def live_leases(self) -> list[str]:
        """Each live lease in `state.db`, as `<node> (<agent>)`. Read through a plain connection,
        as `migrate_state` reads, so it never opens the estate through the schema check."""
        conn = self._plain_connection()
        try:
            return _live_leases(conn)
        finally:
            conn.close()

    def _migrate_state(
        self,
        conn: sqlite3.Connection,
        *,
        migrate: bool = False,
        before_commit: Callable[[int], None] | None = None,
        jobs_hold: bool = False,
    ) -> int | None:
        """Every `state.db` connection passes here, and only `migrate_state` passes `migrate`:
        opening the estate never changes its schema, so a build that carries a migration cannot
        lock an older tm out of the estate just by reading it. `BEGIN IMMEDIATE` takes SQLite's
        write lock before the real check, so a second migration racing this one blocks here and
        then re-reads `user_version` and finds nothing left to do.
        """
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == STATE_SCHEMA_VERSION:
            return None
        if version > STATE_SCHEMA_VERSION:
            raise StateSchemaTooNew(version, running=self.state_db.resolve() in _OPENED)
        has_nodes = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
        ).fetchone()
        if not has_nodes:
            if migrate:
                raise StateNotInitialized(self.state_db)
            return None  # uninitialised directory: `tm init` creates it at the current version
        if not migrate:
            raise StateSchemaTooOld(version, self.state_backup(version))
        # Off explicitly, not left to the build's SQLITE_DEFAULT_FOREIGN_KEYS: a rebuild drops
        # `nodes`, and under enforced foreign keys that drop cascades into every table
        # referencing it. Before BEGIN, because SQLite ignores this pragma inside a transaction.
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > STATE_SCHEMA_VERSION:
                raise StateSchemaTooNew(version)
            if version < STATE_SCHEMA_VERSION:
                running = _running_jobs(conn) if jobs_hold else []
                if running:
                    raise JobsRunning(running)
                self._back_up_state(version)
            for target in range(version + 1, STATE_SCHEMA_VERSION + 1):
                # Not `executescript`: it commits whatever transaction is already open before
                # it runs a single statement, which would drop the lock above and let a second
                # connection start migrating too.
                step = STATE_MIGRATIONS[target]
                if isinstance(step, str):
                    for statement in _statements(step):
                        conn.execute(statement)
                elif (done := step(conn)) is not None:
                    self.migrated.extend(done.lines)
                    self.wrappers.extend(done.wrappers)
                    self.row_timeouts.extend(done.timeouts)
                conn.execute(f"PRAGMA user_version = {target}")
            if before_commit is not None:
                before_commit(version)
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
        return version if version < STATE_SCHEMA_VERSION else None

    def _back_up_state(self, schema: int) -> None:
        # Read through a second connection: SQLite's backup API answers SQLITE_BUSY, which
        # Python's backup() retries forever, from a source that holds a write transaction. The
        # caller holds one, so nothing commits between this copy and the migration.
        source = self._plain_connection()
        try:
            target = sqlite3.connect(str(self.state_backup(schema)))
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()

    def _close_dead_threads_connections(self) -> None:
        dead: list[tuple[threading.Thread, sqlite3.Connection]] = []
        with self._all_conns_lock:
            alive, self._all_conns = self._all_conns, []
            for owner, conn in alive:
                (self._all_conns if owner.is_alive() else dead).append((owner, conn))
        for _, conn in dead:
            conn.close()

    def _thread_conn(self, name: str, db_path: Path, load_vec: bool = False) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, name, None)
        if conn is None:
            conn = self._create_connection(db_path, load_vec=load_vec)
            setattr(self._local, name, conn)
        return conn

    @property
    def _spec_tx_depth(self) -> int:
        """>0 while this thread holds `spec_transaction()` open: its repository calls skip
        their own commit, so a run of writes lands as one commit or none. Per thread, like the
        connection, so another thread's writes keep committing."""
        return int(getattr(self._local, "spec_tx_depth", 0))

    @_spec_tx_depth.setter
    def _spec_tx_depth(self, value: int) -> None:
        self._local.spec_tx_depth = value

    @property
    def in_transaction(self) -> bool:
        return self._spec_tx_depth > 0

    @contextmanager
    def get_state_connection(self) -> Generator[sqlite3.Connection]:
        conn: sqlite3.Connection | None = getattr(self._local, "state", None)
        if conn is None:
            conn = self._thread_conn("state", self.state_db, load_vec=True)
        elif self._spec_tx_depth == 0:
            # A held connection outlives a migration another process runs; a new one was
            # checked as it opened.
            check_state_schema(conn)
        try:
            yield conn
        except BaseException:
            # A write that raised after sqlite3 opened its implicit transaction would otherwise
            # keep the write lock for as long as this long-lived thread idles. Inside
            # `spec_transaction()` the outermost frame owns the rollback.
            if self._spec_tx_depth == 0 and conn.in_transaction:
                conn.rollback()
            raise

    def spec_commit(self, conn: sqlite3.Connection) -> None:
        """The commit every repository write ends with -- except while `spec_transaction()`
        is open, where the caller wants one commit (or one rollback) for the whole run rather
        than one per write, so a later write failing does not leave an earlier one visible."""
        if self._spec_tx_depth == 0:
            conn.commit()

    def after_commit(self, action: Callable[[], None]) -> None:
        """Runs `action` once this thread's open `spec_transaction()` commits, and never if it
        rolls back; at once outside one. The ledger is another database, so an entry written
        inside a write that is then refused would otherwise outlive it."""
        if self._spec_tx_depth == 0:
            action()
        else:
            self._local.after_commit.append(action)

    @contextmanager
    def spec_transaction(self) -> Generator[sqlite3.Connection]:
        with self.get_state_connection() as conn:
            if self._spec_tx_depth == 0:
                self._local.after_commit = []
                if not conn.in_transaction:
                    # Reads inside the transaction decide its writes, so they run under the
                    # write lock: a claim cannot commit between a writer's read and its write.
                    conn.execute("BEGIN IMMEDIATE")
            self._spec_tx_depth += 1
            try:
                yield conn
            except BaseException:
                if self._spec_tx_depth == 1:
                    conn.rollback()
                raise
            else:
                if self._spec_tx_depth == 1:
                    conn.commit()
            finally:
                self._spec_tx_depth -= 1
            if self._spec_tx_depth == 0:
                pending, self._local.after_commit = self._local.after_commit, []
                for action in pending:
                    action()

    @contextmanager
    def get_ledger_connection(self) -> Generator[sqlite3.Connection]:
        yield self._thread_conn("ledger", self.ledger_db)

    @contextmanager
    def get_cache_connection(self) -> Generator[sqlite3.Connection]:
        yield self._thread_conn("cache", self.cache_db)

    def close(self) -> None:
        """Close every thread's cached connections. Optional -- process exit does this too --
        but a long-lived caller (the web server) that wants to drop file handles explicitly can."""
        with self._all_conns_lock:
            conns, self._all_conns = self._all_conns, []
        for _, conn in conns:
            conn.close()
        self._local = threading.local()

    def init_all(self, vector_dimensions: int = 384) -> None:
        with self.get_state_connection() as conn:
            conn.executescript(STATE_SCHEMA_SQL)
            conn.executescript(NODE_REV_TRIGGERS_SQL)
            conn.execute(vec_nodes_sql(vector_dimensions))
            conn.execute(f"PRAGMA user_version = {STATE_SCHEMA_VERSION}")
            conn.commit()

        with self.get_ledger_connection() as conn:
            conn.executescript(LEDGER_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

        with self.get_cache_connection() as conn:
            conn.executescript(CACHE_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

        tombstone = (
            f"taskmanager {taskmanager.__version__} owns this directory; its estate is in "
            "state.db. This file is not a database, so an older tm fails here instead of "
            "opening an empty estate.\n"
        )
        for name in _TOMBSTONES:
            (self.taskmanager_dir / name).write_text(tombstone, encoding="utf-8")

    def is_initialized(self) -> bool:
        if not self.state_db.exists():
            return False
        try:
            with self.get_state_connection() as conn:
                row = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='nodes'"
                ).fetchone()
                return bool(row)
        except sqlite3.Error, OSError:
            return False

    @staticmethod
    def archive_pre_lifecycle(root: Path) -> Path:
        """Move a pre-lifecycle estate's databases under `.taskmanager/archive-<timestamp>/`,
        untouched, so `init_all` can start a fresh one. Nothing is ever deleted."""
        tm_dir = root / ".taskmanager"
        if not DatabaseManager(tm_dir).is_pre_lifecycle():
            raise ValueError(f"{tm_dir} holds no pre-lifecycle estate to archive")
        stamp = datetime.now(tz=UTC).strftime("%Y%m%dT%H%M%S%fZ")
        archive = tm_dir / f"archive-{stamp}"
        archive.mkdir()
        for name in _LEGACY_FILES:
            for suffix in ("", "-wal", "-shm"):
                src = tm_dir / f"{name}{suffix}"
                if src.exists():
                    src.rename(archive / src.name)
        return archive
