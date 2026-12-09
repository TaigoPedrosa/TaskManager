"""Discovery holds a task's implement claim until each of its verifications has been seen red
where its work is absent, and holds a task with no verification or no declared file."""

import importlib.util
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from lifecycle_estate import add, gated, make_estate, on_branch, unsynced  # noqa: F401
from support.schemas import before_schema_24, before_schema_25
from typer.testing import CliRunner, Result

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import Action, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.schema import MIGRATED_PROOF, STATE_SCHEMA_VERSION
from taskmanager.engine.claims import Claims
from taskmanager.engine.selection.holds_after import blocked_reason, unproved_reason

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()

DELIVERABLE = "out.txt"
UNPROVED = f"unproved: {DELIVERABLE} never seen red (tm verify run T1)"
SEED_SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def estate(tmp_path: Path) -> tuple[Claims, Path]:
    return make_estate(tmp_path, config=gated("api")), tmp_path / "estate"


def discovered(root: Path) -> tuple[list[str], dict[str, str]]:
    """The ids discovery offers for a claim, and each held id with its reason."""
    payload = json.loads(ok(root, "wave", "discover", "--session", "s").stdout.splitlines()[0])
    held = dict(line.split(": ", 1) for line in payload["held"])
    return [n["id"] for n in payload["chosen"]], held


def check(claims: Claims, node_id: str, target: str = DELIVERABLE) -> NodeVerification:
    row = NodeVerification(
        node_id=node_id, verification_type=VerificationType.FILE_EXISTS, target_path=target
    )
    claims.nodes.add_verification(row)
    return row


def result(row: NodeVerification, **fields: Any) -> VerificationRecord:
    base: dict[str, Any] = {
        "node_id": row.node_id,
        "row_key": row.row_key,
        "commit_sha": "c0ffee1234567",
        "on_own_branch": False,
        "passed": False,
        "timed_out": False,
        "ran_at": datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        "ran_by": "cli",
    }
    return VerificationRecord.model_validate(base | fields)


def reason(claims: Claims, node_id: str, action: Action = Action.IMPLEMENT) -> str | None:
    snap = claims.snapshots.build()
    return blocked_reason(snap.graph_data().nodes[node_id], snap, action)


# -- through the real CLI ---------------------------------------------------------------------


def test_an_imported_task_is_held_until_tm_verify_run_sees_its_missing_deliverable(
    tmp_path: Path,
) -> None:
    _, root = estate(tmp_path)
    task = {
        "id": "T1",
        "title": "writes the deliverable",
        "target_repo": "api",
        "verifications": [{"type": "file_exists", "target_path": DELIVERABLE}],
    }
    doc = tmp_path / "doc.json"
    doc.write_text(
        json.dumps(
            {
                "spec": {"id": "S", "title": "S"},
                "plans": [{"id": "P", "title": "P", "tasks": [task]}],
            }
        ),
        encoding="utf-8",
    )
    ok(root, "import", "-f", str(doc))

    _, held = discovered(root)
    refused = tm(root, "task", "start", "T1", "--agent", "a", "--session", "s")

    assert held["T1"] == UNPROVED
    assert refused.exit_code == 3 and UNPROVED in " ".join(refused.output.split())

    assert tm(root, "verify", "run", "T1").exit_code == 1

    chosen, held = discovered(root)
    assert "T1" in chosen and "T1" not in held
    rows = json.loads(ok(root, "verify", "list", "T1", "--json").stdout)
    assert rows[0]["last"]["passed"] is False and rows[0]["last"]["on_own_branch"] is False


def test_a_run_at_the_branchs_base_proves_a_row_its_own_branch_already_passes(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    check(claims, "T1")
    on_branch(root / "api", "tm/T1", DELIVERABLE, "work")

    ok(root, "verify", "run", "T1")
    assert discovered(root)[1]["T1"] == UNPROVED

    assert tm(root, "verify", "run", "T1", "--ref", "origin/main").exit_code == 1
    assert "T1" in discovered(root)[0]


# -- what holds a task ------------------------------------------------------------------------


def test_a_task_with_no_verification_is_held(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", files=["a.py"], checks=False)

    assert discovered(root)[1]["T1"] == "no verifications"


def test_a_task_whose_rows_name_no_file_and_that_declares_none_is_held(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="suite",
            expected_pattern="true",
        )
    )

    assert reason(claims, "T1") == "no declared_files"


@pytest.mark.parametrize(
    "fields",
    [
        {"passed": True},
        {"timed_out": True},
        {"on_own_branch": True},
    ],
    ids=["a pass", "a timeout", "a red on its own branch"],
)
def test_a_result_that_is_not_a_red_without_the_work_proves_nothing(
    tmp_path: Path, fields: dict[str, bool]
) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = check(claims, "T1")
    claims.nodes.add_verification_results([result(row, **fields)])

    assert reason(claims, "T1") == UNPROVED


def test_one_red_without_the_work_proves_a_row_whatever_ran_after_it(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = check(claims, "T1")
    claims.nodes.add_verification_results([result(row), result(row, passed=True)])

    assert reason(claims, "T1") is None


def test_each_unproved_row_is_named_and_a_proved_one_is_not(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    proved = check(claims, "T1", "a.txt")
    check(claims, "T1", "b.txt")
    check(claims, "T1", "c.txt")
    claims.nodes.add_verification_results([result(proved)])

    assert reason(claims, "T1") == "unproved: b.txt, c.txt never seen red (tm verify run T1)"


def test_a_row_replaced_after_its_proof_starts_unproved(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    old = check(claims, "T1", "old.txt")
    claims.nodes.add_verification_results([result(old)])
    assert reason(claims, "T1") is None

    stored = claims.nodes.get_verifications("T1")[0]
    assert stored.id is not None
    claims.nodes.remove_verification("T1", stored.id)
    check(claims, "T1", "new.txt")

    assert reason(claims, "T1") == "unproved: new.txt never seen red (tm verify run T1)"


def test_the_hold_reads_only_an_implement_claim(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", status=Status.IMPLEMENTED, checks=False)
    snap = claims.snapshots.build()

    assert unproved_reason(snap.graph_data().nodes["T1"], snap) == "no verifications"
    assert reason(claims, "T1", Action.MERGE) is None


def test_a_container_takes_no_implement_step_so_its_own_rows_never_hold_it(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "P", kind=NodeKind.PLAN)
    add(claims, "T1", parent="P", checks=False)
    check(claims, "P", "plan.txt")
    check(claims, "T1")
    claims.nodes.add_verification_results([result(claims.nodes.get_verifications("T1")[0])])

    chosen, held = discovered(root)

    assert "T1" in chosen and "P" not in held


# -- what the suite seeds ---------------------------------------------------------------------


def seed_estate() -> ModuleType:
    spec = importlib.util.spec_from_file_location("seed_estate", SEED_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_a_task_the_lifecycle_helper_seeds_is_offered_and_claimed_for_implement(
    tmp_path: Path,
) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1")

    assert reason(claims, "T1") is None
    assert "T1" in discovered(root)[0]
    assert claims.start("T1", "agent-a", "s1").action == Action.IMPLEMENT


@pytest.mark.parametrize("deliverable", ["", "shared.txt"], ids=["seeded row", "its own row"])
def test_a_task_the_web_seed_adds_is_offered_and_claimed_for_implement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deliverable: str
) -> None:
    for key, value in {"NAME": "Seed", "EMAIL": "seed@example.com"}.items():
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", value)
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", value)
    module = seed_estate()
    seed = module.Seed(tmp_path)
    module.base(seed, review=False)
    node = seed.add("S1-P1", "ready", "Ready to build", check=deliverable)

    chosen, held = discovered(tmp_path)

    assert node in chosen and node not in held
    assert seed.claim(node)["action"] == Action.IMPLEMENT.value


# -- the migration ----------------------------------------------------------------------------


def test_tm_db_migrate_proves_every_existing_row_and_keeps_a_live_lease(tmp_path: Path) -> None:
    claims, root = estate(tmp_path)
    add(claims, "T1", checks=False)
    running = check(claims, "T1")
    claims.nodes.add_verification_results([result(running)])
    step = claims.start("T1", "agent-a", "s1")
    assert step.token is not None
    add(claims, "T2", files=["b.py"], checks=False)
    waiting = check(claims, "T2", "b.txt")
    claims.nodes.db.close()
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        conn.execute("DELETE FROM verification_results")
        before_schema_25(conn)
        before_schema_24(conn)
        conn.execute("PRAGMA user_version = 21")
        conn.commit()
        leases = conn.execute("SELECT * FROM leases").fetchall()

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert f"from schema 21 to {STATE_SCHEMA_VERSION}" in migrated
    assert "Kept the lease of T1 (agent-a)" in migrated
    with closing(sqlite3.connect(state_db)) as conn:
        assert conn.execute("SELECT * FROM leases").fetchall() == leases
        assert conn.execute("PRAGMA user_version").fetchone() == (STATE_SCHEMA_VERSION,) == (25,)
        stored = conn.execute(
            "SELECT node_id, row_key, commit_sha, on_own_branch, passed, timed_out, ran_by "
            "FROM verification_results ORDER BY id"
        ).fetchall()
    assert stored == [
        ("T1", running.row_key, None, 0, 0, 0, MIGRATED_PROOF),
        ("T2", waiting.row_key, None, 0, 0, 0, MIGRATED_PROOF),
    ]
    assert "T2" in discovered(root)[0]
    rows = json.loads(ok(root, "verify", "list", "T2", "--json").stdout)
    assert rows[0]["last"] is None
    repo = NodeRepository(DatabaseManager(root / ".taskmanager"))
    assert repo.last_verification_results() == {}
    assert [r.ran_by for r in repo.get_verification_results("T2")] == [MIGRATED_PROOF]
    ok(root, "task", "heartbeat", "T1", "--agent", "agent-a", "--token", step.token)


def test_a_migrations_proof_is_never_a_rows_last_run(tmp_path: Path) -> None:
    claims, _ = estate(tmp_path)
    add(claims, "T1", checks=False)
    row = check(claims, "T1")
    claims.nodes.add_verification_results(
        [result(row, passed=True), result(row, ran_by=MIGRATED_PROOF, commit_sha=None)]
    )

    last = claims.nodes.last_verification_results(["T1"])

    assert last[("T1", row.row_key)].passed is True
    assert reason(claims, "T1") is None
