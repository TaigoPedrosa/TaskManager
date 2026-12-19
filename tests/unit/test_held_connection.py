import hashlib
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.closing import closed_with_test
from support.schemas import NEWER_STEP, from_a_newer_tm
from test_state_migration import copy_of

from taskmanager.cli.main import main
from taskmanager.core.enums import EmbeddingProviderType, NodeKind
from taskmanager.core.models import LedgerEvent, Node
from taskmanager.db.connection import (
    DatabaseManager,
    StateConnection,
    StateSchemaTooNew,
    StateSchemaTooOld,
    check_state_schema,
)
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.state_registry import applied_through, steps
from taskmanager.engine import stores
from taskmanager.engine.archive import (
    archive_path,
    archived_repo,
    refuse_clashing_archive,
)
from taskmanager.engine.config import EmbeddingsConfig
from taskmanager.engine.search import MockEmbeddingProvider, SearchEngine
from taskmanager.engine.stores import Store, merge_into

RESTART = (
    f"state.db took the state steps {NEWER_STEP} after this tm process opened it: restart it "
    "with the installed tm"
)
UPGRADE = f"state.db holds state steps this tm does not know: {NEWER_STEP}: upgrade tm"
DIMS = 8


def _estate(root: Path) -> Path:
    """A current estate holding spec S1, copied from one made by a manager this process then
    drops: `init_all` opens the file before it has a schema, so making it records nothing."""
    tm_dir = root / ".taskmanager"
    copy_of("current-with-s1", _make_estate, tm_dir)
    return tm_dir


def _make_estate(tm_dir: Path) -> None:
    with DatabaseManager(tm_dir) as maker:
        maker.init_all(vector_dimensions=DIMS)
        NodeRepository(maker).save_node(Node(id="S1", kind=NodeKind.SPEC, title="before"))


def _take_a_newer_step(db_file: Path) -> None:
    conn = sqlite3.connect(db_file)
    try:
        from_a_newer_tm(conn)
        conn.commit()
    finally:
        conn.close()


def _title(db_file: Path, node_id: str) -> str | None:
    conn = sqlite3.connect(db_file)
    try:
        row = conn.execute("SELECT title FROM nodes WHERE id = ?", (node_id,)).fetchone()
    finally:
        conn.close()
    return None if row is None else str(row[0])


def _manager(tm_dir: Path) -> DatabaseManager:
    return closed_with_test(DatabaseManager(tm_dir))


def _archived(root: Path) -> NodeRepository:
    repo = archived_repo(root)
    closed_with_test(repo.db)
    return repo


def _opened(tm_dir: Path) -> DatabaseManager:
    db = _manager(tm_dir)
    with db.get_state_connection() as conn:
        assert applied_through(conn, steps()[-1].name)
    return db


def _raise_version_as_the_next_statement_starts(db: DatabaseManager) -> None:
    """Another process migrates between this thread's use check and its write: the held
    connection's next statement after the check starts only once `state.db` is newer."""
    with db.get_state_connection() as conn:
        pass
    fired: list[str] = []

    def trace(sql: str) -> None:
        # The check's own reads come before the statement it lets through.
        if fired or sql.startswith("PRAGMA user_version") or "state_steps_applied" in sql:
            return
        fired.append(sql)
        _take_a_newer_step(db.state_db)

    conn.set_trace_callback(trace)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_a_held_connection_refuses_a_schema_raised_after_it_opened_with_restart(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    _take_a_newer_step(db.state_db)

    with pytest.raises(StateSchemaTooNew) as refused, db.get_state_connection():
        pass

    assert str(refused.value) == RESTART


def test_a_new_manager_in_the_process_that_opened_the_estate_refuses_with_restart(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    _take_a_newer_step(db.state_db)

    with (
        pytest.raises(StateSchemaTooNew) as refused,
        _manager(db.dir).get_state_connection(),
    ):
        pass

    assert str(refused.value) == RESTART


def test_an_estate_opened_through_a_relative_path_refuses_with_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _estate(tmp_path)
    monkeypatch.chdir(tmp_path)
    db = _opened(Path(".taskmanager"))
    _take_a_newer_step(db.state_db)

    with pytest.raises(StateSchemaTooNew) as held, db.get_state_connection():
        pass
    with (
        pytest.raises(StateSchemaTooNew) as fresh,
        _manager(Path(".taskmanager")).get_state_connection(),
    ):
        pass

    assert str(held.value) == RESTART
    assert str(fresh.value) == RESTART


def test_a_fresh_process_opening_the_moved_estate_is_told_to_upgrade(tmp_path: Path) -> None:
    db = _opened(_estate(tmp_path))
    _take_a_newer_step(db.state_db)
    probe = (
        "import sys\n"
        "from pathlib import Path\n"
        "from taskmanager.db.connection import DatabaseManager, StateSchemaTooNew\n"
        "try:\n"
        "    with DatabaseManager(Path(sys.argv[1])).get_state_connection():\n"
        "        pass\n"
        "except StateSchemaTooNew as exc:\n"
        "    print(exc)\n"
    )

    done = subprocess.run(
        [sys.executable, "-c", probe, str(db.dir)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == UPGRADE


def test_an_estate_this_process_never_opened_is_still_upgrade_tm_beside_one_it_did(
    tmp_path: Path,
) -> None:
    _opened(_estate(tmp_path / "a"))
    other = _estate(tmp_path / "b")
    _take_a_newer_step(other / "state.db")

    with pytest.raises(StateSchemaTooNew) as refused, _manager(other).get_state_connection():
        pass

    assert str(refused.value) == UPGRADE


def test_an_older_estate_this_process_opened_is_still_refused_as_too_old(tmp_path: Path) -> None:
    db = _opened(_estate(tmp_path))
    first, *rest = [s.name for s in steps()]
    conn = sqlite3.connect(db.state_db)
    try:
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (first,))
        conn.commit()
    finally:
        conn.close()

    with (
        pytest.raises(StateSchemaTooOld) as refused,
        _manager(db.dir).get_state_connection(),
    ):
        pass

    assert str(refused.value) == (
        f"state.db lacks the state steps {first}; run `tm db migrate`, which copies it to "
        f"{db.dir / f'state.db.schema{max(rest)}.bak'} and then applies every state step it "
        "lacks keeping every lease, then run this command again"
    )


def test_a_held_connection_refuses_a_step_taken_back_out_with_tm_db_migrate(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    last = steps()[-1].name
    conn = sqlite3.connect(db.state_db)
    try:
        conn.execute("DELETE FROM state_steps_applied WHERE name = ?", (last,))
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(StateSchemaTooOld, match="run `tm db migrate`"), db.get_state_connection():
        pass


def test_a_repository_write_begun_after_the_schema_moved_is_rolled_back_at_commit(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    _raise_version_as_the_next_statement_starts(db)

    with pytest.raises(StateSchemaTooNew) as refused:
        NodeRepository(db).save_node(Node(id="S1", kind=NodeKind.SPEC, title="after"))

    assert str(refused.value) == RESTART
    assert _title(db.state_db, "S1") == "before"


def test_a_spec_transaction_begun_after_the_schema_moved_rolls_back_and_runs_no_after_commit(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    ran: list[str] = []
    _raise_version_as_the_next_statement_starts(db)

    with pytest.raises(StateSchemaTooNew) as refused, db.spec_transaction():
        NodeRepository(db).save_node(Node(id="S1", kind=NodeKind.SPEC, title="after"))
        LedgerRepository(db).append(
            LedgerEvent(
                timestamp=datetime.now(tz=UTC), actor_id="a", command="spec.update", target_id="S1"
            )
        )
        db.after_commit(lambda: ran.append("after"))

    assert str(refused.value) == RESTART
    assert _title(db.state_db, "S1") == "before"
    assert ran == []
    ledger = sqlite3.connect(db.ledger_db)
    try:
        assert ledger.execute("SELECT count(*) FROM ledger_events").fetchone()[0] == 0
    finally:
        ledger.close()


def test_the_restore_clash_check_refuses_a_state_db_that_moved_and_writes_nothing(
    tmp_path: Path,
) -> None:
    source = _estate(tmp_path / "source")
    stores.copy(source.parent, "S1", Store.hot, Store.archive)
    db = _opened(_estate(tmp_path / "here"))
    _archived(db.dir.parent)
    _take_a_newer_step(db.state_db)
    before = _sha256(db.state_db)

    with pytest.raises(StateSchemaTooNew) as refused:
        refuse_clashing_archive(db.dir.parent, archive_path(source.parent))

    assert str(refused.value) == RESTART
    assert _sha256(db.state_db) == before
    assert _title(db.state_db, "S1") == "before"


def test_a_merge_into_an_archive_that_moved_is_rolled_back_at_commit(tmp_path: Path) -> None:
    source = _estate(tmp_path / "source")
    NodeRepository(_manager(source)).save_node(Node(id="S2", kind=NodeKind.SPEC, title="incoming"))
    stores.copy(source.parent, "S2", Store.hot, Store.archive)
    here = _estate(tmp_path / "here").parent
    _archived(here)
    _take_a_newer_step(archive_path(here))

    with pytest.raises(StateSchemaTooNew) as refused:
        merge_into(here, archive_path(source.parent), Store.archive)

    assert str(refused.value) == RESTART
    assert _title(archive_path(here), "S2") is None


def _write_lock_free(db_file: Path) -> bool:
    other = sqlite3.connect(db_file, timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError:
        return False
    else:
        other.rollback()
        return True
    finally:
        other.close()


def test_a_refused_commit_rolls_back_and_frees_the_write_lock_for_the_next_writer(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    _take_a_newer_step(db.state_db)
    conn = sqlite3.connect(db.state_db, factory=StateConnection)
    try:
        conn.execute("UPDATE nodes SET title = 'after' WHERE id = 'S1'")
        with pytest.raises(StateSchemaTooNew):
            conn.commit()
        free = _write_lock_free(db.state_db)
    finally:
        conn.close()

    assert free
    assert _title(db.state_db, "S1") == "before"


def test_a_with_block_that_raises_rolls_back_and_frees_the_write_lock(tmp_path: Path) -> None:
    db = _opened(_estate(tmp_path))
    conn = sqlite3.connect(db.state_db, factory=StateConnection)
    try:
        with pytest.raises(LookupError), conn:
            conn.execute("UPDATE nodes SET title = 'after' WHERE id = 'S1'")
            raise LookupError
        free = _write_lock_free(db.state_db)
    finally:
        conn.close()

    assert free
    assert _title(db.state_db, "S1") == "before"


def test_a_commit_holding_no_transaction_is_not_refused_after_the_schema_moved(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    conn = sqlite3.connect(db.state_db, factory=StateConnection)
    try:
        assert conn.execute("SELECT title FROM nodes").fetchall() == [("before",)]
        _take_a_newer_step(db.state_db)
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("factory", [sqlite3.Connection, StateConnection])
def test_the_schema_check_on_an_estate_this_process_never_opened_says_upgrade(
    tmp_path: Path, factory: type[sqlite3.Connection]
) -> None:
    state_db = _estate(tmp_path) / "state.db"
    _take_a_newer_step(state_db)
    conn = sqlite3.connect(state_db, factory=factory)
    try:
        with pytest.raises(StateSchemaTooNew) as refused:
            check_state_schema(conn)
    finally:
        conn.close()

    assert str(refused.value) == UPGRADE


def test_a_use_reads_the_schema_once_and_a_use_inside_a_spec_transaction_does_not(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    with db.get_state_connection() as conn:
        pass
    outer: list[str] = []
    inner: list[str] = []

    conn.set_trace_callback(outer.append)
    try:
        with db.get_state_connection():
            pass
        with db.spec_transaction():
            conn.set_trace_callback(inner.append)
            with db.get_state_connection():
                pass
            conn.set_trace_callback(None)
    finally:
        conn.set_trace_callback(None)

    assert outer.count("PRAGMA user_version") == 2
    assert "PRAGMA user_version" not in inner


def _engine(db: DatabaseManager) -> SearchEngine:
    settings = EmbeddingsConfig(provider=EmbeddingProviderType.MOCK, dimensions=DIMS)
    return SearchEngine(db, MockEmbeddingProvider(DIMS), settings)


def _indexed(db: DatabaseManager) -> SearchEngine:
    engine = _engine(db)
    engine.index()
    assert _vectors(db.state_db) > 0
    return engine


def _vectors(state_db: Path) -> int:
    """The rows `vec_nodes` holds, read from its rowid table, which a reader without the vec
    extension can open; a drop and re-create of `vec_nodes` empties it."""
    conn = sqlite3.connect(state_db)
    try:
        return int(conn.execute("SELECT count(*) FROM vec_nodes_rowids").fetchone()[0])
    finally:
        conn.close()


def test_a_rebuild_of_the_vector_index_refuses_a_moved_schema_before_it_drops_the_index(
    tmp_path: Path,
) -> None:
    db = _opened(_estate(tmp_path))
    engine = _indexed(db)
    vectors = _vectors(db.state_db)
    _take_a_newer_step(db.state_db)

    with pytest.raises(StateSchemaTooNew) as refused:
        engine.index(rebuild=True)

    assert str(refused.value) == RESTART
    assert _vectors(db.state_db) == vectors


def test_the_index_ddl_rechecks_the_schema_after_the_use_check_passed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = _opened(_estate(tmp_path))
    engine = _indexed(db)
    vectors = _vectors(db.state_db)

    def migrated_meanwhile(_conn: sqlite3.Connection) -> bool:
        _take_a_newer_step(db.state_db)
        return True

    monkeypatch.setattr(engine, "_never_indexed", migrated_meanwhile)

    with pytest.raises(StateSchemaTooNew) as refused:
        engine.index()

    assert str(refused.value) == RESTART
    assert _vectors(db.state_db) == vectors


@pytest.mark.parametrize(("running", "text"), [(False, UPGRADE), (True, RESTART)])
def test_the_too_new_refusal_carries_the_text_for_whether_the_process_had_opened_it(
    running: bool, text: str
) -> None:
    assert str(StateSchemaTooNew([NEWER_STEP], running=running)) == text
    assert str(StateSchemaTooNew([NEWER_STEP])) == UPGRADE


@pytest.mark.parametrize(
    ("running", "text"),
    [
        (False, "state.db is schema 1000001, newer than this tm: upgrade tm"),
        (
            True,
            (
                "state.db moved to schema 1000001 after this tm process opened it: restart it "
                "with the installed tm"
            ),
        ),
    ],
)
def test_a_schema_past_the_registry_is_refused_by_its_number(running: bool, text: str) -> None:
    assert str(StateSchemaTooNew(1_000_001, running=running)) == text


def test_the_console_entry_prints_the_restart_text_with_exit_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = _opened(_estate(tmp_path))
    _take_a_newer_step(db.state_db)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["tm", "task", "list", "-C", str(tmp_path)])
    capsys.readouterr()

    with pytest.raises(SystemExit) as exited:
        main()

    out, err = capsys.readouterr()
    assert exited.value.code == 1
    assert " ".join(err.split()) == RESTART, out + err
    assert out == ""


def test_a_state_connection_a_finished_thread_opened_closes_from_another_thread(
    tmp_path: Path,
) -> None:
    db = _manager(_estate(tmp_path))

    def use() -> None:
        with db.get_state_connection():
            pass

    worker = threading.Thread(target=use)
    worker.start()
    worker.join(timeout=30)
    assert not worker.is_alive(), "the worker thread did not finish its use within 30 s"

    db.close()


def test_a_fresh_estate_boots_through_the_console_entry(tmp_path: Path) -> None:
    root = tmp_path / "fresh"
    root.mkdir()

    made = subprocess.run(
        [
            sys.executable,
            "-c",
            "from taskmanager.cli.main import main; main()",
            "init",
            "-C",
            str(root),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert made.returncode == 0, made.stdout + made.stderr
    assert NodeRepository(_manager(root / ".taskmanager")).list_nodes() == []
