"""Each verification run is stored per row with the commit it read, and every reader shows each
row's last result: `tm verify list`, `tm task get --json`, the web body, export and restore."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from lifecycle_estate import (  # noqa: F401
    add,
    branch_at,
    gated,
    git,
    make_estate,
    make_repo,
    on_branch,
    unsynced,
    worked,
)
from support.schemas import (
    before_schema_18,
    before_schema_19,
    before_schema_20,
    before_schema_21,
    holds_every_step,
    pre_registry,
)
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import Merge, Status
from taskmanager.db import state_registry
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import ARCHIVE_FILE, archive_path, archive_spec, unarchive_spec
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import Gate, ProjectConfig, RepoConfig
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.engine.verification import VerificationEngine
from taskmanager.web.archived import archive_stores, close_stores
from taskmanager.web.bodies import BodyRepos, build_bodies

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()

RESULT_FIELDS = {
    "commit_sha",
    "on_own_branch",
    "passed",
    "timed_out",
    "ran_at",
    "ran_by",
    "started_at",
    "seconds",
}


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def run(root: Path, *args: str) -> None:
    """`tm verify run`, which exits 1 when a row fails."""
    res = tm(root, "verify", "run", *args)
    assert res.exit_code in (0, 1), res.output


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def estate(tmp_path: Path, config: ProjectConfig | None = None) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path, config=config or gated("api"))
    return claims, tmp_path / "estate"


def check(claims: Claims, node_id: str, target: str) -> NodeVerification:
    row = NodeVerification(
        node_id=node_id, verification_type=VerificationType.FILE_EXISTS, target_path=target
    )
    claims.nodes.add_verification(row)
    return row


def results(root: Path, node_id: str) -> list[VerificationRecord]:
    with DatabaseManager(root / ".taskmanager") as db:
        return NodeRepository(db).get_verification_results(node_id)


def listed(root: Path, node_id: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(ok(root, "verify", "list", node_id, "--json").stdout)
    return rows


def record(node_id: str, key: str, **fields: Any) -> VerificationRecord:
    base: dict[str, Any] = {
        "node_id": node_id,
        "row_key": key,
        "commit_sha": "c0ffee1234567",
        "on_own_branch": False,
        "passed": False,
        "timed_out": False,
        "ran_at": datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        "ran_by": "cli",
    }
    return VerificationRecord.model_validate(base | fields)


def bodies(root: Path, ids: list[str]) -> dict[str, dict[str, Any]]:
    with DatabaseManager(root / ".taskmanager") as db:
        nodes, jobs, cache = NodeRepository(db), JobRepository(db), CacheRepository(db)
        view = DisplayView(SnapshotBuilder(nodes, RuntimeRepository(db), jobs), cache, 300)
        assets = db.taskmanager_dir / "assets"
        return build_bodies(view, ids, repos=BodyRepos(nodes, jobs, cache, 300, assets))


# -- what a run writes ------------------------------------------------------------------------


def test_a_run_on_the_tasks_own_branch_records_its_commit_as_holding_the_tasks_work(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "a.txt")
    check(claims, "T1", "b.txt")
    sha = on_branch(root / "api", "tm/T1", "a.txt", "work")

    run(root, "T1")

    stored = results(root, "T1")
    assert [(r.passed, r.commit_sha, r.on_own_branch, r.ran_by) for r in stored] == [
        (True, sha, True, "cli"),
        (False, sha, True, "cli"),
    ]
    assert len({r.ran_at for r in stored}) == 1


def test_a_red_at_the_base_is_recorded_without_the_tasks_work(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = check(claims, "T1", "a.txt")
    on_branch(root / "api", "tm/T1", "a.txt", "work")
    base = git(root / "api", "rev-parse", "origin/main")

    run(root, "T1", "--ref", "origin/main")

    [stored] = results(root, "T1")
    assert stored == record(
        "T1",
        row.row_key,
        commit_sha=base,
        ran_at=stored.ran_at,
        on_own_branch=False,
        started_at=stored.started_at,
        seconds=stored.seconds,
    )


def test_a_branch_with_nothing_past_its_base_and_a_missing_branch_hold_no_own_work(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    add(claims, "T2", checks=False)
    check(claims, "T1", "a.txt")
    check(claims, "T2", "a.txt")
    branch_at(root / "api", "tm/T1")
    base = git(root / "api", "rev-parse", "origin/main")

    for node_id in ("T1", "T2"):
        run(root, node_id)

    for node_id in ("T1", "T2"):
        [stored] = results(root, node_id)
        assert (stored.commit_sha, stored.on_own_branch) == (base, False)


def _remote_missing(claims: Claims) -> None:
    add(claims, "T1", checks=False)


def _target_unborn(claims: Claims) -> None:
    add(claims, "S", NodeKind.SPEC)
    spec = claims.nodes.get_node("S")
    assert spec is not None
    claims.nodes.save_node(spec.model_copy(update={"frontmatter": {"land_on": "release/unborn"}}))
    add(claims, "T1", parent="S", checks=False)


@pytest.mark.parametrize(
    ("remote", "arrange"),
    [("nowhere", _remote_missing), (None, _target_unborn)],
    ids=["remote-missing", "target-unborn"],
)
def test_with_no_base_to_read_any_history_shared_with_the_branch_counts_as_its_work(
    tmp_path: Path, remote: str | None, arrange: Any
) -> None:
    repo = RepoConfig(
        push=True, gates={"main": Gate(failing_pattern=r"^(FAIL \S+)$", command="true")}
    )
    if remote is not None:
        repo = repo.model_copy(update={"remote": remote})
    claims, root = estate(tmp_path, ProjectConfig(repos={"api": repo}))
    arrange(claims)
    check(claims, "T1", "a.txt")
    branch_at(root / "api", "tm/T1")

    run(root, "T1", "--ref", "tm/T1")

    [stored] = results(root, "T1")
    assert (stored.commit_sha, stored.on_own_branch) == (
        git(root / "api", "rev-parse", "tm/T1"),
        True,
    )


def test_the_landings_run_records_its_results_at_the_ref_it_read(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "P", NodeKind.PLAN)
    add(claims, "P-a", parent="P", merge=Merge.PARENT, checks=False)
    check(claims, "P-a", "README.md")
    branch_at(root / "api", "tm/P")
    sha = on_branch(root / "api", "tm/P-a", "b.txt", "work", base="tm/P")

    assert claims.verify("P", "tm/P-a").passed

    [stored] = results(root, "P-a")
    assert (stored.passed, stored.commit_sha, stored.on_own_branch) == (True, sha, True)


def test_a_landings_rows_are_stored_as_run_by_its_job_and_hold_their_own_start_and_seconds(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "README.md")

    assert claims.verify("T1", "origin/main", ran_by="land-0123456789ab").passed
    assert claims.verify("T1", "origin/main").passed

    landed, direct = results(root, "T1")
    assert (landed.ran_by, direct.ran_by) == ("land-0123456789ab", "cli")
    for stored in (landed, direct):
        assert stored.started_at is not None
        assert stored.seconds is not None
        assert stored.seconds >= 0
    [last] = listed(root, "T1")
    assert last["last"]["seconds"] == direct.seconds
    assert last["last"]["started_at"] == direct.started_at.isoformat().replace("+00:00", "Z")


def test_a_cached_pass_and_a_row_with_no_ref_are_recorded_with_what_they_read(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = NodeVerification(
        id=1, node_id="T1", verification_type=VerificationType.TEST_COMMAND, target_path="true"
    )
    engine = VerificationEngine(root, CacheRepository(claims.nodes.db))
    sha = git(root / "api", "rev-parse", "origin/main")

    first, again = (engine.verify_all([row], {"T1": "api"}, "origin/main") for _ in range(2))
    [unread] = VerificationEngine(root).verify_all([row])

    assert [(r.commit_sha, r.cached) for r in (*first, *again)] == [(sha, False), (sha, True)]
    assert unread.commit_sha is None


# -- the row's key --------------------------------------------------------------------------


def test_a_row_renumbered_keeps_its_results_and_a_changed_row_has_none(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = check(claims, "T1", "README.md")
    other = check(claims, "T1", "b.txt")
    run(root, "T1", "--ref", "origin/main")
    for v in (row, other):
        assert v.id is not None
        ok(root, "verify", "remove", "T1", str(v.id))
    ok(root, "verify", "add", "T1", "--type", "file_exists", "--target", "README.md")
    ok(root, "verify", "add", "T1", "--type", "file_exists", "--target", "c.txt")

    renumbered, changed = listed(root, "T1")

    assert renumbered["id"] != row.id
    assert renumbered["last"]["passed"] is True
    assert set(renumbered["last"]) == RESULT_FIELDS
    assert changed["last"] is None


# -- readers ----------------------------------------------------------------------------------


def test_verify_list_shows_each_rows_last_run(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    rows = [check(claims, "T1", f"{n}.txt") for n in ("a", "b", "c", "d")]
    when = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    claims.nodes.add_verification_results(
        [
            record("T1", rows[0].row_key, passed=True, on_own_branch=True),
            record("T1", rows[1].row_key, timed_out=True, commit_sha=None),
            record("T1", rows[2].row_key, passed=True),
            record("T1", rows[2].row_key, ran_at=when.replace(hour=10)),
        ]
    )

    wide = runner.invoke(app, ["verify", "list", "T1", "-C", str(root)], env={"COLUMNS": "300"})
    table = " ".join(wide.stdout.split())

    assert "PASS c0ffee1 own branch 2026-12-01 09:30 cli" in table
    assert "TIMEOUT no commit 2026-12-01 09:30 cli" in table
    assert "FAIL c0ffee1 2026-12-01 10:30 cli" in table
    assert "never run" in table
    assert [r["last"] and r["last"]["passed"] for r in listed(root, "T1")] == [
        True,
        False,
        False,
        None,
    ]


def test_the_row_cell_and_the_brief_show_the_seconds_a_row_took_and_none_when_it_holds_none(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    timed, untimed = check(claims, "T1", "a.txt"), check(claims, "T1", "b.txt")
    claims.nodes.add_verification_results(
        [
            record("T1", timed.row_key, passed=True, seconds=4.25),
            record("T1", untimed.row_key, passed=True),
        ]
    )

    wide = runner.invoke(app, ["verify", "list", "T1", "-C", str(root)], env={"COLUMNS": "300"})
    table = " ".join(wide.stdout.split())
    brief = ok(root, "render", "T1", "--view", "subagent").stdout

    assert "PASS c0ffee1 2026-12-01 09:30 4.2 s cli" in table
    assert "PASS c0ffee1 2026-12-01 09:30 cli" in table
    assert "own branch" not in table
    assert "base, 4.2 s, by cli" in brief
    assert "base, by cli" in brief


def test_task_get_carries_each_rows_last_result(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "README.md")
    check(claims, "T1", "b.txt")
    run(root, "T1", "--ref", "origin/main")
    sha = git(root / "api", "rev-parse", "origin/main")

    doc = json.loads(ok(root, "task", "get", "T1", "--json").stdout)

    lasts = [v["last"] for v in doc["verifications"]]
    assert [(last["passed"], last["commit_sha"]) for last in lasts] == [(True, sha), (False, sha)]


def test_the_web_body_carries_each_rows_last_result_from_the_cli_run(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "README.md")
    check(claims, "T1", "b.txt")
    run(root, "T1", "--ref", "origin/main")
    stored = results(root, "T1")

    [passed, failed] = bodies(root, ["T1"])["T1"]["verifications"]

    assert passed["last"] == stored[0].last()
    assert failed["last"]["passed"] is False
    assert set(passed["last"]) == RESULT_FIELDS


def test_an_empty_id_list_reads_no_result(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)

    assert claims.nodes.last_verification_results([]) == {}


# -- export, restore and the archive ----------------------------------------------------------


def test_export_and_restore_keep_every_result_with_its_node(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "README.md")
    check(claims, "T1", "b.txt")
    for _ in range(2):
        run(root, "T1", "--ref", "origin/main")
    before = results(root, "T1")
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "_tasks.json").read_text())
    assert len(doc["tasks"][0]["verification_results"]) == 4

    restored = restore_root(tmp_path)
    ok(restored, "restore", str(dump))
    ok(restored, "restore", str(dump))

    assert results(restored, "T1") == before
    assert [r["last"]["passed"] for r in listed(restored, "T1")] == [True, False]


def test_a_restore_of_an_export_without_results_stores_none(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "_tasks.json").read_text())
    del doc["tasks"][0]["verification_results"]
    (dump / "_tasks.json").write_text(json.dumps(doc))

    restored = restore_root(tmp_path)
    ok(restored, "restore", str(dump))

    assert results(restored, "T1") == []


def test_a_restore_of_results_exported_without_times_stores_none(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1", "README.md")
    run(root, "T1", "--ref", "origin/main")
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "_tasks.json").read_text())
    [exported] = doc["tasks"][0]["verification_results"]
    assert exported["seconds"] is not None
    for key in ("started_at", "seconds"):
        del exported[key]
    (dump / "_tasks.json").write_text(json.dumps(doc))

    restored = restore_root(tmp_path)
    ok(restored, "restore", str(dump))

    [stored] = results(restored, "T1")
    assert (stored.started_at, stored.seconds) == (None, None)


def test_a_restore_refuses_a_malformed_result_naming_its_node(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "_tasks.json").read_text())
    doc["tasks"][0]["verification_results"] = [{"row_key": "k", "passed": "maybe"}]
    (dump / "_tasks.json").write_text(json.dumps(doc))

    res = tm(restore_root(tmp_path), "restore", str(dump))

    assert res.exit_code == 1
    assert "T1's verification results" in " ".join(res.output.split())


def restore_root(tmp_path: Path) -> Path:
    """A new estate root holding the repository the exported tasks name."""
    root = tmp_path / "elsewhere" / "estate"
    make_repo(root, "api")
    return root


def finished_spec(claims: Claims) -> NodeVerification:
    add(claims, "Z", NodeKind.SPEC, status=Status.COMPLETED)
    add(claims, "Z-T", parent="Z", status=Status.COMPLETED, checks=False)
    row = check(claims, "Z-T", "README.md")
    claims.nodes.add_verification_results([record("Z-T", row.row_key, passed=True)])
    return row


def test_results_move_with_their_spec_into_the_archive_and_back(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    finished_spec(claims)
    before = results(root, "Z-T")

    archive_spec(root, "Z")

    assert results(root, "Z-T") == []
    with DatabaseManager(root / ".taskmanager") as db:
        stores = archive_stores(root, CacheRepository(db), 300, db.taskmanager_dir / "assets")
        try:
            [cold] = build_bodies(stores[0], ["Z-T"], repos=stores[1])["Z-T"]["verifications"]
        finally:
            close_stores(stores)
    assert cold["last"] == before[0].last()

    unarchive_spec(root, "Z")

    assert results(root, "Z-T") == before


def test_a_restored_archive_from_before_the_results_table_is_merged(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    finished_spec(claims)
    archive_spec(root, "Z")
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    with closing(sqlite3.connect(dump / ARCHIVE_FILE)) as conn:
        conn.execute("DROP TABLE verification_results")
        conn.commit()

    restored = tmp_path / "restored"
    ok(restored, "restore", str(dump))

    with closing(sqlite3.connect(archive_path(restored))) as conn:
        assert conn.execute("SELECT id FROM nodes WHERE id = 'Z-T'").fetchall() == [("Z-T",)]
        assert conn.execute("SELECT * FROM verification_results").fetchall() == []


# -- the migration ----------------------------------------------------------------------------


def test_tm_db_migrate_from_schema_14_adds_the_table_and_keeps_a_live_lease(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1")
    step = claims.start("T1", "agent-a", "s1")
    claims.nodes.db.close()
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        pre_registry(conn, 14)
        conn.execute("DROP TABLE verification_results")
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        before_schema_18(conn)
        conn.execute("ALTER TABLE node_findings DROP COLUMN tip")
        conn.commit()
        leases = conn.execute("SELECT * FROM leases").fetchall()

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert "from schema 14;" in migrated
    assert "Kept the lease of T1 (agent-a)" in migrated
    fresh = sqlite3.connect(":memory:")
    try:
        state_registry.create(fresh)
        schema = (
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE tbl_name = 'verification_results' ORDER BY name"
        )
        with closing(sqlite3.connect(state_db)) as conn:
            assert conn.execute("SELECT * FROM leases").fetchall() == [
                (*lease, None, lease[6]) for lease in leases
            ]
            assert conn.execute(schema).fetchall() == fresh.execute(schema).fetchall()
            assert holds_every_step(conn)
    finally:
        fresh.close()
    assert step.token is not None
    worked(claims, "T1")
    ok(root, "verify", "run", "T1", "--ref", "tm/T1")
    ok(root, "task", "complete", "T1", "--agent", "agent-a", "--token", step.token)
