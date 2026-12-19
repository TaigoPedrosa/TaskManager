import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from support.leases import take_lease
from support.schemas import without_step
from typer.testing import CliRunner, Result

from taskmanager.cli.main import app
from taskmanager.core.models import Job, Lease
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine import stores
from taskmanager.engine.archive import archive_due
from taskmanager.engine.deleted import delete_blockers
from taskmanager.engine.stores import Store

runner = CliRunner()
TABLES = (
    "nodes",
    "node_sections",
    "node_relations",
    "node_verifications",
    "node_conditions",
    "node_findings",
    "node_notes",
    "verification_results",
    "jobs",
)
# Each store numbers these rows for itself.
NUMBERED = frozenset({"node_verifications", "verification_results"})
LONG_AFTER = timedelta(days=30)


class Stopped(Exception):
    pass


@pytest.fixture(autouse=True)
def _no_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TM_SESSION", raising=False)


def run(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def tm(root: Path, *args: str) -> str:
    done = run(root, *args)
    assert done.exit_code == 0, f"tm {' '.join(args)}: {done.output} {done.exception!r}"
    return done.stdout


def db(root: Path, store: Store) -> Path:
    return stores.path(root, store)


def audit(root: Path) -> Path:
    return root / ".taskmanager" / "audit.db"


def ledger(root: Path, store: Store) -> Path:
    return audit(root) if store is Store.hot else db(root, store)


def rows(file: Path, table: str) -> list[tuple[object, ...]]:
    """Every row of `table` but its `rev`, which moves with each insert beneath a node, and the
    id of a row each store numbers for itself."""
    skipped = {"rev", "id"} if table in NUMBERED else {"rev"}
    with closing(sqlite3.connect(file)) as conn:
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({table})") if c[1] not in skipped]
        return conn.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY 1, 2, 3").fetchall()


def snapshot(file: Path) -> dict[str, list[tuple[object, ...]]]:
    return {table: rows(file, table) for table in TABLES}


def emptied() -> dict[str, list[tuple[object, ...]]]:
    return {table: [] for table in TABLES}


def events(file: Path, ids: list[str]) -> list[tuple[object, ...]]:
    """The ledger rows of `ids` and of their sections, in order, without the id each store
    numbers for itself."""
    with closing(sqlite3.connect(file)) as conn:
        found = conn.execute(
            "SELECT timestamp, actor_id, command, target_id, payload_json, diff_json "
            "FROM ledger_events ORDER BY id"
        ).fetchall()
    return [row for row in found if str(row[3]).split(":")[0] in ids]


def edges(file: Path, table: str) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(file)) as conn:
        return conn.execute(
            f"SELECT source_id, target_id, relation_type FROM {table} "
            "WHERE relation_type <> 'contains' ORDER BY 1, 2, 3"
        ).fetchall()


def deletions(root: Path) -> list[tuple[object, ...]]:
    with closing(sqlite3.connect(db(root, Store.deleted))) as conn:
        return conn.execute("SELECT spec_id, from_store, by, why FROM deletions").fetchall()


def sql(file: Path, statement: str, *args: object) -> None:
    with closing(sqlite3.connect(file)) as conn:
        conn.execute(statement, args)
        conn.commit()


def spec(root: Path, slug: str) -> list[str]:
    """A spec holding a plan holding a task, and their ids."""
    plan, task = f"{slug}-P", f"{slug}-P-T"
    tm(root, "spec", "add", f"Spec {slug}", "--slug", slug)
    tm(root, "plan", "add", "Plan", "--spec", slug, "--slug", "P")
    tm(root, "task", "add", "Task", "--plan", plan, "--slug", "T")
    return [slug, plan, task]


def abandon(root: Path, ids: list[str]) -> None:
    """Abandons the task, which rolls its plan and spec up to ABANDONED."""
    tm(root, "task", "abandon", ids[-1], "--note", "dropped")


def decision(root: Path, blocks: str) -> str:
    raised = tm(root, "decision", "add", "Build it?", "--option", "go|Go|", "--blocks", blocks)
    return raised.split("Raised decision ")[1].split()[0]


def merge_job(root: Path, node_id: str, target: str, state: JobState) -> None:
    with DatabaseManager(root / ".taskmanager") as manager:
        JobRepository(manager).create(
            Job(kind=JobKind.MERGE, node_id=node_id, repo="core", target=target, state=state)
        )


def lease(root: Path, task_id: str) -> None:
    with DatabaseManager(root / ".taskmanager") as manager:
        taken = Lease(
            task_id=task_id, agent_id="a", session_id="s", branch_name=f"tm/{task_id}", token="t"
        )
        take_lease(RuntimeRepository(manager), taken, [])


def trash(root: Path) -> list[str]:
    """A spec with a plan, a task, an answered decision blocking only it, sections, a merge onto
    its own branch and an edge out to a hot spec; its ids, the decision's last."""
    ids = spec(root, "S")
    spec(root, "H")
    tm(root, "section", "set", "S:context", "why it exists")
    tm(root, "section", "set", "S-P-T:brief", "what it builds")
    tm(root, "task", "depends", "S-P-T", "--add", "H-P-T")
    answered = decision(root, "S-P-T")
    tm(root, "decision", "answer", answered, "--option", "go")
    merge_job(root, "S-P-T", "tm/S-P", JobState.SUCCEEDED)
    return [*ids, answered]


def delete(root: Path, spec_id: str = "S", *args: str) -> str:
    return tm(root, "spec", "delete", spec_id, "--why", "trash", "--by", "alice", *args)


def test_delete_moves_a_hot_spec_with_its_history_into_deleted_db(estate: Path) -> None:
    ids = trash(estate)
    before = snapshot(db(estate, Store.hot))
    history = events(audit(estate), ids)
    assert ("section_set", "S-P-T:brief") in [row[2:4] for row in history]

    assert "Deleted spec S" in delete(estate)

    left = snapshot(db(estate, Store.hot))
    assert all(row[0] not in ids for table in TABLES for row in left[table])
    assert [row[0] for row in left["nodes"]] == ["H", "H-P", "H-P-T"]
    held = snapshot(db(estate, Store.deleted))
    assert held["nodes"] == [row for row in before["nodes"] if row[0] in ids]
    assert held["node_sections"] == [r for r in before["node_sections"] if r[0] in ids]
    assert held["jobs"] == before["jobs"]
    moved = events(db(estate, Store.deleted), ids)
    assert moved[:-1] == history
    assert events(audit(estate), ids) == []
    *_, actor, command, target, payload, _ = moved[-1]
    assert (actor, command, target) == ("alice", "spec_delete", "S")
    assert json.loads(str(payload)) == {"from": "hot", "why": "trash"}
    assert deletions(estate) == [("S", "hot", "alice", "trash")]
    assert edges(db(estate, Store.deleted), "external_relations") == [
        ("S-P-T", "H-P-T", "depends_on")
    ]
    assert edges(db(estate, Store.hot), "node_relations") == []


def test_undelete_restores_every_row_and_the_edge(estate: Path) -> None:
    ids = trash(estate)
    before = snapshot(db(estate, Store.hot))
    history = events(audit(estate), ids)
    delete(estate)

    assert "Undeleted spec S" in tm(estate, "spec", "undelete", "S", "--by", "bob")

    assert snapshot(db(estate, Store.hot)) == before
    assert snapshot(db(estate, Store.deleted)) == emptied()
    restored = events(audit(estate), ids)
    assert restored[:-2] == history
    assert [row[1:4] for row in restored[-2:]] == [
        ("alice", "spec_delete", "S"),
        ("bob", "spec_undelete", "S"),
    ]
    assert json.loads(str(restored[-1][4])) == {"to": "hot"}
    assert events(db(estate, Store.deleted), ids) == []
    assert deletions(estate) == []
    assert edges(db(estate, Store.deleted), "external_relations") == []
    assert edges(db(estate, Store.hot), "node_relations") == [
        ("S-P-T", "H-P-T", "depends_on"),
        ("S-P-T", ids[-1], "depends_on"),
    ]


def test_delete_and_undelete_from_the_archive_end_back_in_archive_db(estate: Path) -> None:
    ids = spec(estate, "S")
    tm(estate, "section", "set", "S-P-T:brief", "what it builds")
    abandon(estate, ids)
    tm(estate, "spec", "archive", "S")
    left = ("2026-12-01T09:30:00+00:00", "tm", "section_set", "S-P-T:context", "{}", "{}")
    sql(
        audit(estate),
        "INSERT INTO ledger_events (timestamp, actor_id, command, target_id, payload_json, "
        "diff_json) VALUES (?, ?, ?, ?, ?, ?)",
        *left,
    )
    before = snapshot(db(estate, Store.archive))
    history = events(db(estate, Store.archive), ids)

    delete(estate)

    assert snapshot(db(estate, Store.archive)) == emptied()
    assert snapshot(db(estate, Store.deleted)) == before
    assert events(audit(estate), ids) == []
    moved = events(db(estate, Store.deleted), ids)
    assert moved[: len(history)] == history
    assert left in moved
    assert json.loads(str(moved[-1][4])) == {"from": "archive", "why": "trash"}
    assert deletions(estate) == [("S", "archive", "alice", "trash")]

    tm(estate, "spec", "undelete", "S", "--by", "bob")

    assert snapshot(db(estate, Store.archive)) == before
    assert snapshot(db(estate, Store.deleted)) == emptied()
    back = events(db(estate, Store.archive), ids)
    assert left in back
    assert back[-1][1:4] == ("bob", "spec_undelete", "S")
    assert json.loads(str(back[-1][4])) == {"to": "archive"}
    assert events(audit(estate), ids) == []
    assert deletions(estate) == []


def test_spec_list_deleted_names_from_deleted_at_by_and_why(estate: Path) -> None:
    abandon(estate, spec(estate, "S"))
    delete(estate)

    table = tm(estate, "spec", "list", "--deleted")
    as_json = json.loads(tm(estate, "spec", "list", "--deleted", "--json"))
    as_yaml = yaml.safe_load(tm(estate, "spec", "list", "--deleted", "--yaml"))

    for heading in ("ID", "Title", "Status", "From", "Deleted at", "By", "Why"):
        assert heading in table
    [entry] = as_json
    assert list(entry) == ["id", "title", "status", "from", "deleted_at", "by", "why"]
    assert {k: v for k, v in entry.items() if k != "deleted_at"} == {
        "id": "S",
        "title": "Spec S",
        "status": "ABANDONED",
        "from": "hot",
        "by": "alice",
        "why": "trash",
    }
    for value in ("Spec S", "ABANDONED", "hot", "alice", "trash"):
        assert value in table
    assert as_yaml == as_json
    refused = run(estate, "spec", "list", "--archived", "--deleted")
    assert refused.exit_code == 1
    assert "--archived and --deleted name two stores" in refused.stderr


def test_spec_list_deleted_keeps_only_the_status_and_state_asked_for(estate: Path) -> None:
    abandon(estate, spec(estate, "S"))
    spec(estate, "R")
    delete(estate)
    delete(estate, "R")

    def listed(*args: str) -> list[str]:
        return [
            row["id"]
            for row in json.loads(tm(estate, "spec", "list", "--deleted", "--json", *args))
        ]

    assert listed() == ["S", "R"]
    assert listed("--status", "ABANDONED") == ["S"]
    assert listed("--state", "ABANDONED") == ["S"]
    assert listed("--status", "READY") == ["R"]
    assert listed("--state", "DONE") == []


def blocked_when_done(root: Path) -> str:
    sql(db(root, Store.hot), "UPDATE nodes SET status = 'DONE', on_target = 1 WHERE id = 'S'")
    return "'S' is DONE: its work is on its target"


def blocked_when_on_target(root: Path) -> str:
    sql(db(root, Store.hot), "UPDATE nodes SET on_target = 1 WHERE id = 'S'")
    return "S is on its target"


def blocked_by_a_squash_line(root: Path) -> str:
    tm(root, "section", "set", "S:merge", "squash: core 0123abcd")
    return "S:merge records a squash onto its target"


def blocked_by_a_reopened_node_whose_merge_reached_the_target(root: Path) -> str:
    sql(db(root, Store.hot), "UPDATE nodes SET merge = 'spec' WHERE id = 'S-P-T'")
    merge_job(root, "S-P-T", "main", JobState.SUCCEEDED)
    return "put it on main"


def blocked_by_a_merge_spec_node_on_target(root: Path) -> str:
    sql(db(root, Store.hot), "UPDATE nodes SET merge = 'spec', on_target = 1 WHERE id = 'S-P'")
    return "S-P merges onto the spec's target and is on it"


def blocked_in_a_step(root: Path) -> str:
    sql(
        db(root, Store.hot),
        "UPDATE nodes SET status = 'IMPLEMENTING', claimed_from = 'READY' WHERE id = 'S-P-T'",
    )
    return "S-P-T is IMPLEMENTING, in a step"


def blocked_by_a_live_lease(root: Path) -> str:
    lease(root, "S-P-T")
    return "S-P-T holds a live lease"


def blocked_by_a_live_job(root: Path) -> str:
    merge_job(root, "S-P-T", "tm/S-P", JobState.RUNNING)
    return "S-P-T has a running job"


def blocked_by_an_open_decision_inside(root: Path) -> str:
    return f"decision {decision(root, 'S-P-T')} is open"


def blocked_by_an_open_decision_blocking_a_node_outside(root: Path) -> str:
    return f"decision {decision(root, 'S-P-T,H-P-T')} is open and also blocks nodes outside"


def blocked_by_an_open_decision_about_a_node_inside(root: Path) -> str:
    raised = decision(root, "H-P-T")
    sql(
        db(root, Store.hot),
        "UPDATE nodes SET frontmatter_json = "
        "json_set(frontmatter_json, '$.decision.subject', 'S-P') WHERE id = ?",
        raised,
    )
    return f"decision {raised} is open about S-P"


def blocked_by_a_hot_dependent(root: Path) -> str:
    tm(root, "task", "depends", "H-P-T", "--add", "S-P-T")
    return "H-P-T depends on S-P-T, which is READY"


def blocked_by_superseding_a_hot_node(root: Path) -> str:
    tm(root, "task", "supersede", "H-P-T", "S-P-T")
    return "S-P-T supersedes H-P-T, a hot node outside the spec"


@pytest.mark.parametrize(
    "blocker",
    [
        blocked_when_done,
        blocked_when_on_target,
        blocked_by_a_squash_line,
        blocked_by_a_reopened_node_whose_merge_reached_the_target,
        blocked_by_a_merge_spec_node_on_target,
        blocked_in_a_step,
        blocked_by_a_live_lease,
        blocked_by_a_live_job,
        blocked_by_an_open_decision_inside,
        blocked_by_an_open_decision_blocking_a_node_outside,
        blocked_by_an_open_decision_about_a_node_inside,
        blocked_by_a_hot_dependent,
        blocked_by_superseding_a_hot_node,
    ],
)
def test_each_delete_blocker_refuses_naming_it_and_writes_nothing(
    estate: Path, blocker: Callable[[Path], str]
) -> None:
    spec(estate, "S")
    spec(estate, "H")
    named = blocker(estate)
    stores.ensure(estate, Store.deleted)
    stored = {store: snapshot(db(estate, store)) for store in Store}
    ledgers = {store: events(ledger(estate, store), ["S", "S-P", "S-P-T"]) for store in Store}

    refused = run(estate, "spec", "delete", "S", "--why", "trash", "--by", "alice")

    assert refused.exit_code == 1
    assert "'S' cannot be deleted: " in refused.stderr
    assert named in refused.stderr
    assert {store: snapshot(db(estate, store)) for store in Store} == stored
    assert {s: events(ledger(estate, s), ["S", "S-P", "S-P-T"]) for s in Store} == ledgers
    assert deletions(estate) == []


def test_edges_into_it_a_lapsed_lease_and_a_merge_onto_its_own_branch_hold_nothing(
    estate: Path,
) -> None:
    ids = spec(estate, "S")
    spec(estate, "H")
    archived = spec(estate, "A")
    tm(estate, "task", "depends", "A-P-T", "--add", "S-P")
    abandon(estate, archived)
    tm(estate, "spec", "archive", "A")
    tm(estate, "task", "supersede", "S-P-T", "H-P-T")
    lease(estate, "S-P")
    sql(db(estate, Store.hot), "UPDATE leases SET last_heartbeat = '2020-01-01 00:00:00'")
    merge_job(estate, "S-P-T", "tm/S-P", JobState.SUCCEEDED)

    delete(estate)

    assert [row[0] for row in rows(db(estate, Store.deleted), "nodes")] == ids
    assert edges(db(estate, Store.deleted), "external_relations") == [
        ("A-P-T", "S-P", "depends_on"),
        ("H-P-T", "S-P-T", "supersedes"),
    ]
    assert edges(db(estate, Store.archive), "external_relations") == [
        ("A-P-T", "S-P", "depends_on")
    ]


def test_delete_without_by_or_tm_session_is_refused(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec(estate, "S")

    for verb in (("delete", "S", "--why", "trash"), ("undelete", "S")):
        refused = run(estate, "spec", *verb)
        assert refused.exit_code == 1
        assert "name who moves it with --by, or set TM_SESSION" in refused.stderr
    assert [row[0] for row in rows(db(estate, Store.hot), "nodes")] == ["S", "S-P", "S-P-T"]

    monkeypatch.setenv("TM_SESSION", "TM-SM")
    tm(estate, "spec", "delete", "S", "--why", "trash")

    assert deletions(estate) == [("S", "hot", "TM-SM", "trash")]


def test_a_delete_or_undelete_naming_no_deleted_spec_is_refused(estate: Path) -> None:
    ids = spec(estate, "S")

    for args, said in (
        (("delete", "NOPE", "--why", "w"), "spec 'NOPE' is in neither the hot nor the archive"),
        (("delete", "S-P-T", "--why", "w"), "'S-P-T' is a task: only a spec is deleted"),
        (("undelete", "S"), "spec 'S' is not deleted"),
    ):
        refused = run(estate, "spec", *args, "--by", "alice")
        assert refused.exit_code == 1
        assert said in refused.stderr
    assert delete_blockers(estate, "NOPE") == [
        "spec 'NOPE' is in neither the hot nor the archive store"
    ]
    assert delete_blockers(estate, "S") == []
    assert [row[0] for row in rows(db(estate, Store.hot), "nodes")] == ids


@contextmanager
def interleaved(
    monkeypatch: pytest.MonkeyPatch, at_call: int, between: Callable[[], object]
) -> Iterator[None]:
    """`between` runs once, after the `at_call`-th subtree read and before its first write."""
    real = stores.subtree
    calls = []

    @contextmanager
    def racing(
        manager: DatabaseManager, spec_id: str, store: Store
    ) -> Iterator[sqlite3.Connection]:
        with real(manager, spec_id, store) as conn:
            calls.append(spec_id)
            if len(calls) == at_call:
                between()
            yield conn

    with monkeypatch.context() as patch:
        patch.setattr(stores, "subtree", racing)
        yield


def test_a_delete_racing_archive_due_leaves_the_spec_in_one_cold_store(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = spec(estate, "S")
    abandon(estate, ids)
    later = datetime.now(tz=UTC) + LONG_AFTER

    # The delete's move reads its subtree, then archive_due moves the spec whole.
    with interleaved(monkeypatch, 2, lambda: archive_due(estate, later)):
        lost = run(estate, "spec", "delete", "S", "--why", "trash", "--by", "alice")

    assert lost.exit_code == 1
    assert "'S' is being moved to archive" in lost.stderr
    assert [row[0] for row in rows(db(estate, Store.archive), "nodes")] == ids
    assert rows(db(estate, Store.deleted), "nodes") == []
    assert rows(db(estate, Store.hot), "nodes") == []
    assert deletions(estate) == []

    tm(estate, "spec", "unarchive", "S")
    failures: list[tuple[str, str]] = []

    # archive_due reads the blockers twice, then its move reads its subtree, then the delete
    # moves the spec whole.
    with interleaved(monkeypatch, 3, lambda: delete(estate)):
        archived = archive_due(estate, later, lambda s, exc: failures.append((s, str(exc))))

    assert archived == []
    assert failures == [("S", "'S' is being moved to deleted")]
    assert [row[0] for row in rows(db(estate, Store.deleted), "nodes")] == ids
    assert rows(db(estate, Store.archive), "nodes") == []
    assert rows(db(estate, Store.hot), "nodes") == []


def test_a_blocker_that_appears_after_the_first_read_refuses_the_move(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec(estate, "S")
    stores.ensure(estate, Store.deleted)
    before = snapshot(db(estate, Store.hot))

    with interleaved(monkeypatch, 2, lambda: lease(estate, "S-P-T")):
        refused = run(estate, "spec", "delete", "S", "--why", "trash", "--by", "alice")

    assert refused.exit_code == 1
    assert "'S' cannot be deleted: S-P-T holds a live lease" in refused.stderr
    assert snapshot(db(estate, Store.hot)) == before
    assert snapshot(db(estate, Store.deleted)) == emptied()
    assert deletions(estate) == []


@pytest.mark.parametrize("before", [1, 2, 3])
def test_a_task_added_beneath_the_spec_while_it_moves_goes_with_it(
    estate: Path, monkeypatch: pytest.MonkeyPatch, before: int
) -> None:
    """The task commits just before the move's `before`-th transaction takes the write lock."""
    ids = [*spec(estate, "S"), "S-P-U"]
    real = stores.DatabaseManager
    transactions = []

    class Racing(real):  # type: ignore[misc, valid-type]
        @contextmanager
        def spec_transaction(self) -> Iterator[sqlite3.Connection]:
            transactions.append(self)
            if len(transactions) == before:
                tm(estate, "task", "add", "Late", "--plan", "S-P", "--slug", "U")
            with super().spec_transaction() as conn:
                yield conn

    with monkeypatch.context() as patch:
        patch.setattr(stores, "DatabaseManager", Racing)
        delete(estate)

    assert len(transactions) == len(stores._STEPS)
    assert [row[0] for row in rows(db(estate, Store.hot), "nodes")] == []
    assert [row[0] for row in rows(db(estate, Store.deleted), "nodes")] == ids
    held = rows(db(estate, Store.deleted), "node_relations")
    assert ("S-P", "S-P-U", "contains") in [row[:3] for row in held]
    assert events(audit(estate), ids) == []
    assert ("task_add", "S-P-U") in [row[2:4] for row in events(db(estate, Store.deleted), ids)]


@pytest.mark.parametrize("commits", [1, 2])
def test_a_stopped_delete_or_undelete_is_finished_by_running_it_again(
    estate: Path, monkeypatch: pytest.MonkeyPatch, commits: int
) -> None:
    ids = trash(estate)
    before = snapshot(db(estate, Store.hot))

    def stop(*_: object) -> None:
        raise Stopped

    with monkeypatch.context() as patch:
        patch.setattr(stores, "_STEPS", (*stores._STEPS[:commits], stop))
        stopped = run(estate, "spec", "delete", "S", "--why", "trash", "--by", "alice")
    assert isinstance(stopped.exception, Stopped)
    assert snapshot(db(estate, Store.hot)) == before
    assert deletions(estate) == [("S", "hot", "alice", "trash")]

    tm(estate, "spec", "delete", "S", "--why", "again", "--by", "carol")

    assert snapshot(db(estate, Store.hot))["nodes"] == [
        row for row in before["nodes"] if row[0] not in ids
    ]
    assert deletions(estate) == [("S", "hot", "alice", "trash")]
    moved = events(db(estate, Store.deleted), ids)
    assert [row[2] for row in moved].count("spec_delete") == 1

    with monkeypatch.context() as patch:
        patch.setattr(stores, "_STEPS", (*stores._STEPS[:commits], stop))
        stopped = run(estate, "spec", "undelete", "S", "--by", "bob")
    assert isinstance(stopped.exception, Stopped)
    assert deletions(estate) == [("S", "hot", "alice", "trash")]

    tm(estate, "spec", "undelete", "S", "--by", "bob")

    assert snapshot(db(estate, Store.hot)) == before
    assert snapshot(db(estate, Store.deleted)) == emptied()
    assert deletions(estate) == []
    back = events(audit(estate), ids)
    assert [row[2] for row in back].count("spec_undelete") == 1


def test_an_undeleted_abandoned_spec_waits_its_keep_hours_before_archive_due_moves_it(
    estate: Path,
) -> None:
    ids = spec(estate, "S")
    abandon(estate, ids)
    sql(audit(estate), "UPDATE ledger_events SET timestamp = '2020-01-01T00:00:00+00:00'")
    delete(estate)
    tm(estate, "spec", "undelete", "S", "--by", "bob")
    now = datetime.now(tz=UTC)

    assert archive_due(estate, now + timedelta(hours=71)) == []
    assert [row[0] for row in rows(db(estate, Store.hot), "nodes")] == ids

    assert archive_due(estate, now + timedelta(hours=73)) == ["S"]
    assert [row[0] for row in rows(db(estate, Store.archive), "nodes")] == ids


def where_is(root: Path, node_id: str) -> Store:
    [store] = [s for s in Store if any(r[0] == node_id for r in rows(db(root, s), "nodes"))]
    return store


def assert_the_edge_sits_where_its_ends_do(root: Path) -> None:
    edge = [("A-P-T", "B-P-T", "depends_on")]
    one, other = where_is(root, "A-P-T"), where_is(root, "B-P-T")
    for store in Store:
        joined = edges(db(root, store), "node_relations")
        assert joined == (edge if one is other is store else []), store
        if store is Store.hot:
            continue
        waiting = edges(db(root, store), "external_relations")
        assert waiting == (edge if one is not other and store in (one, other) else []), store


def test_the_pending_edge_invariant_holds_from_hot_to_archive_to_deleted_and_back(
    estate: Path,
) -> None:
    a, b = spec(estate, "A"), spec(estate, "B")
    tm(estate, "task", "depends", "A-P-T", "--add", "B-P-T")
    abandon(estate, a)
    abandon(estate, b)

    for verb, spec_id, expected in (
        ("archive", "A", (Store.archive, Store.hot)),
        ("delete", "B", (Store.archive, Store.deleted)),
        ("delete", "A", (Store.deleted, Store.deleted)),
        ("undelete", "B", (Store.deleted, Store.hot)),
        ("undelete", "A", (Store.archive, Store.hot)),
        ("archive", "B", (Store.archive, Store.archive)),
        ("unarchive", "A", (Store.hot, Store.archive)),
        ("unarchive", "B", (Store.hot, Store.hot)),
    ):
        moved = {"delete": ("--why", "trash", "--by", "a"), "undelete": ("--by", "a")}
        tm(estate, "spec", verb, spec_id, *moved.get(verb, ()))
        assert (where_is(estate, "A-P-T"), where_is(estate, "B-P-T")) == expected
        assert_the_edge_sits_where_its_ends_do(estate)


def test_a_deleted_id_stays_taken_and_names_undelete(estate: Path, tmp_path: Path) -> None:
    tm(estate, "spec", "add", "First")
    tm(estate, "plan", "add", "Plan", "--spec", "S1", "--slug", "P")
    delete(estate, "S1")
    taken = "'S1' is deleted: run tm spec undelete S1"

    assert "Added spec S2" in tm(estate, "spec", "add", "Second")
    refused = run(estate, "spec", "add", "Again", "--slug", "S1")
    assert refused.exit_code == 1
    assert taken in refused.stderr
    document = tmp_path / "plan.json"
    document.write_text(json.dumps({"spec": {"id": "S1", "title": "Again"}}), encoding="utf-8")
    imported = run(estate, "import", "--file", str(document))
    assert imported.exit_code == 1
    assert taken in imported.stderr
    missing = run(estate, "task", "reopen", "S1-P", "--note", "back")
    assert missing.exit_code == 1
    assert "'S1-P' is deleted: run tm spec undelete S1 to bring it back" in missing.stderr


def test_export_and_restore_carry_a_deleted_spec_that_undelete_brings_back(
    estate: Path, estate_template: Path, tmp_path: Path
) -> None:
    ids = trash(estate)
    delete(estate)
    held = snapshot(db(estate, Store.deleted))
    history = events(db(estate, Store.deleted), ids)
    export, other = tmp_path / "export", tmp_path / "other"
    shutil.copytree(estate_template, other, symlinks=True)

    tm(estate, "export", str(export))
    tm(other, "restore", str(export))

    assert snapshot(db(other, Store.deleted)) == held
    assert events(db(other, Store.deleted), ids) == history
    assert deletions(other) == [("S", "hot", "alice", "trash")]
    assert edges(db(other, Store.deleted), "external_relations") == [
        ("S-P-T", "H-P-T", "depends_on")
    ]
    taken = run(other, "spec", "add", "Again", "--slug", "S")
    assert taken.exit_code == 1
    assert "'S' is deleted: run tm spec undelete S" in taken.stderr

    tm(other, "spec", "undelete", "S", "--by", "bob")

    assert snapshot(db(other, Store.deleted)) == emptied()
    assert deletions(other) == []
    assert [row[0] for row in rows(db(other, Store.hot), "nodes")] == sorted(
        ["H", "H-P", "H-P-T", *ids]
    )
    assert ("S-P-T", "H-P-T", "depends_on") in edges(db(other, Store.hot), "node_relations")


@pytest.mark.parametrize("there", ["delete", "archive"])
def test_restore_refuses_a_cold_spec_naming_a_different_spec_held_deleted_here(
    estate: Path, estate_template: Path, tmp_path: Path, there: str
) -> None:
    ids = spec(estate, "S")
    abandon(estate, ids)
    if there == "archive":
        tm(estate, "spec", "archive", "S")
    else:
        delete(estate)
    export, other = tmp_path / "export", tmp_path / "other"
    tm(estate, "export", str(export))
    shutil.copytree(estate_template, other, symlinks=True)
    spec(other, "S")
    delete(other)
    before = {store: snapshot(db(other, store)) for store in Store}

    refused = run(other, "restore", str(export))

    assert refused.exit_code == 1
    assert "'S' names a different node in the destination: nothing was restored" in refused.stderr
    assert {store: snapshot(db(other, store)) for store in Store} == before


def test_a_restore_of_an_export_without_deleted_db_makes_none(
    estate: Path, fresh_estate_template: Path, tmp_path: Path
) -> None:
    spec(estate, "S")
    export, fresh = tmp_path / "export", tmp_path / "fresh"
    shutil.copytree(fresh_estate_template, fresh, symlinks=True)
    tm(estate, "export", str(export))
    assert (export / Store.archive.file).is_file()
    assert not (export / Store.deleted.file).exists()

    tm(fresh, "restore", str(export))

    assert not db(fresh, Store.deleted).exists()
    assert rows(db(fresh, Store.archive), "nodes") == []


def test_render_deleted_prints_a_deleted_spec(estate: Path) -> None:
    spec(estate, "S")
    delete(estate)

    rendered = tm(estate, "render", "S", "--deleted")

    assert "Spec S" in rendered
    assert run(estate, "render", "S").exit_code == 1
    refused = run(estate, "render", "S", "--archived", "--deleted")
    assert refused.exit_code == 1
    assert "--archived and --deleted name two stores" in refused.stderr


def test_db_migrate_migrates_deleted_db_beside_archive_db(fresh_estate: Path) -> None:
    deleted = db(fresh_estate, Store.deleted)
    assert not deleted.exists()

    stores.deleted_repo(fresh_estate).db.close()

    with closing(sqlite3.connect(deleted)) as conn:
        tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}
        assert {"nodes", "ledger_events", "external_relations", "deletions"} <= tables
        without_step(conn, "0005_merge_words")
        conn.execute(
            "INSERT INTO nodes (id, kind, title, status, on_target) "
            "VALUES ('OLD', 'task', 'old', 'COMPLETED', 1)"
        )
        conn.commit()

    migrated = tm(fresh_estate, "db", "migrate")

    assert "deleted.db took the state step 0005_merge_words" in migrated
    with closing(sqlite3.connect(deleted)) as conn:
        assert conn.execute("SELECT status FROM nodes").fetchall() == [("DONE",)]
