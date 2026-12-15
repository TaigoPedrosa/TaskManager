import gc
import shutil
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from import_seed import seed_import
from support.closing import closed_with_test
from support.leases import take_lease
from support.seeds import checkpoint
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType, VerificationType
from taskmanager.core.models import (
    Condition,
    Finding,
    Job,
    Lease,
    LedgerEvent,
    Node,
    NodeRelation,
    NodeSection,
    NodeVerification,
    Note,
)
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import (
    FindingState,
    JobKind,
    JobState,
    Severity,
    Status,
)
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.db.runtime_repo import RuntimeRepository
from taskmanager.engine.archive import archive_spec
from taskmanager.engine.snapshot import DisplayView, SnapshotBuilder
from taskmanager.web.archived import archive_stores, close_stores
from taskmanager.web.bodies import (
    _BODY_PARTS,
    BodyRepos,
    body_items,
    build_bodies,
    refresh_relations,
)


class Estate:
    def __init__(self, root: Path) -> None:
        db = self.db = DatabaseManager(root / ".taskmanager")
        db.init_all()
        self.node_repo = NodeRepository(db)
        self.runtime_repo = RuntimeRepository(db)
        self.job_repo = JobRepository(db)
        self.cache = CacheRepository(db)
        self.builder = SnapshotBuilder(self.node_repo, self.runtime_repo, self.job_repo)
        self.assets_dir = root / ".taskmanager" / "assets"

    def close(self) -> None:
        self.db.close()

    def add(
        self,
        node_id: str,
        kind: NodeKind = NodeKind.TASK,
        parent: str | None = None,
        **fields: object,
    ) -> None:
        self.node_repo.save_node(
            Node.model_validate({"id": node_id, "kind": kind, "title": node_id, **fields})
        )
        if parent is not None:
            self.node_repo.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )

    def depend(self, dependent: str, dependency: str) -> None:
        self.node_repo.add_relation(
            NodeRelation(
                source_id=dependent, target_id=dependency, relation_type=RelationType.DEPENDS_ON
            )
        )

    def view(self) -> DisplayView:
        return DisplayView(self.builder, self.cache, 300)

    def repos(self, condition_ttl: int = 300) -> BodyRepos:
        return BodyRepos(
            node_repo=self.node_repo,
            job_repo=self.job_repo,
            cache=self.cache,
            condition_ttl=condition_ttl,
            assets_dir=self.assets_dir,
        )


@pytest.fixture(scope="session")
def schema_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("schema")
    with DatabaseManager(root / ".taskmanager") as db:
        db.init_all()
    gc.collect()
    checkpoint(root)
    for log in root.rglob("*.db-*"):
        log.unlink()
    return root


def clone(template: Path, dest: Path) -> Path:
    shutil.copytree(template, dest, symlinks=True, dirs_exist_ok=True)
    return dest


@pytest.fixture
def estate(schema_template: Path, tmp_path: Path) -> Generator[Estate]:
    built = Estate(clone(schema_template, tmp_path))
    yield built
    built.close()


def test_build_bodies_carries_lifecycle_relations_sections_and_lease(estate: Estate) -> None:
    estate.add("BLOCKER", status=Status.READY)
    estate.add("T1", status=Status.READY)
    estate.depend("T1", "BLOCKER")
    estate.node_repo.save_section(
        NodeSection(node_id="T1", section_key="notes", ordinal=1, header="## Notes", content="hi")
    )
    take_lease(
        estate.runtime_repo,
        Lease(task_id="T1", agent_id="agent-a", session_id="s1", branch_name="tm/T1"),
        [],
    )

    body = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]

    assert body["node"]["id"] == "T1"
    assert [d["id"] for d in body["dependency_details"]] == ["BLOCKER"]
    assert body["sections"] == [
        {"key": "notes", "header": "## Notes", "content": "hi", "ordinal": 1}
    ]
    assert body["lease"] is not None
    assert body["lease"]["agent_id"] == "agent-a"


def test_build_bodies_carries_the_display_and_phase_for_a_node_awaiting_a_decision(
    estate: Estate,
) -> None:
    estate.add("D1", NodeKind.DECISION)
    estate.add("T1", status=Status.READY)
    estate.depend("T1", "D1")
    view = estate.view()

    body = build_bodies(view, ["T1"], repos=estate.repos())["T1"]

    assert body["display"] == "AWAITING_DECISION"
    assert body["phase"] == "QUEUED"


def test_build_bodies_carries_a_finished_landing_jobs_heartbeat(estate: Estate) -> None:
    landed_at = datetime(2026, 10, 1, 8, 30, tzinfo=UTC)
    estate.add("T1", status=Status.COMPLETED)
    estate.job_repo.create(
        Job(
            kind=JobKind.LAND,
            node_id="T1",
            repo="core",
            target="main",
            state=JobState.SUCCEEDED,
            heartbeat=landed_at,
        )
    )

    jobs = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]["jobs"]

    assert datetime.fromisoformat(jobs[0]["heartbeat"]) == landed_at


def test_refresh_relations_moves_a_stale_bodys_display_once_its_dependency_completes(
    estate: Estate,
) -> None:
    estate.add("A", status=Status.READY)
    estate.add("B", status=Status.READY)
    estate.depend("B", "A")
    stale = build_bodies(estate.view(), ["B"], repos=estate.repos())
    assert stale["B"]["display"] != "READY"

    a = estate.node_repo.get_node("A")
    assert a is not None
    estate.node_repo.save_node(a.model_copy(update={"status": Status.COMPLETED}))
    view = estate.view()

    refreshed = refresh_relations(view, view.snapshot.graph_data(), stale)["B"]

    assert refreshed["display"] == refreshed["node"]["display"] == "READY"
    assert refreshed["phase"] == refreshed["node"]["phase"] == "QUEUED"


def test_build_bodies_lists_a_dependent_the_dependency_finds(estate: Estate) -> None:
    estate.add("BLOCKER", status=Status.READY)
    estate.add("T1", status=Status.READY)
    estate.depend("T1", "BLOCKER")

    body = build_bodies(estate.view(), ["BLOCKER"], repos=estate.repos())["BLOCKER"]

    assert [d["id"] for d in body["dependent_details"]] == ["T1"]


def test_build_bodies_reads_every_job_state_not_only_the_live_ones(estate: Estate) -> None:
    estate.add("T1")
    estate.job_repo.create(
        Job(kind=JobKind.LAND, node_id="T1", repo="core", target="main", state=JobState.SUCCEEDED)
    )

    body = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]

    assert [j["state"] for j in body["jobs"]] == ["succeeded"]


def test_build_bodies_carries_each_finding_with_its_answer(estate: Estate) -> None:
    estate.add("T1")
    estate.add("T2")
    for severity in (Severity.BLOCKING, Severity.MINOR):
        estate.node_repo.add_finding(
            Finding(node_id="T1", severity=severity, at="a.py:f", breaks=severity.value)
        )
    estate.node_repo.answer_finding("T1", 2, FindingState.DISPUTED, "why")

    bodies = build_bodies(estate.view(), ["T1", "T2"], repos=estate.repos())

    assert bodies["T1"]["findings"] == [
        {
            "number": 1,
            "source": "review",
            "severity": "blocking",
            "at": "a.py:f",
            "breaks": "blocking",
            "state": "open",
            "answer": None,
            "tip": None,
            "ruling": None,
            "ruled_by": None,
        },
        {
            "number": 2,
            "source": "review",
            "severity": "minor",
            "at": "a.py:f",
            "breaks": "minor",
            "state": "disputed",
            "answer": "why",
            "tip": None,
            "ruling": None,
            "ruled_by": None,
        },
    ]
    assert bodies["T2"]["findings"] == []


def test_build_bodies_carries_each_note_in_order(estate: Estate) -> None:
    estate.add("T1")
    estate.add("T2")
    for text in ("first", "second"):
        estate.node_repo.add_note(Note(node_id="T1", text=text))

    bodies = build_bodies(estate.view(), ["T1", "T2"], repos=estate.repos())

    assert bodies["T1"]["notes"] == ["first", "second"]
    assert bodies["T2"]["notes"] == []
    assert "checks" not in bodies["T1"]


def test_build_bodies_reads_a_conditions_cached_result(estate: Estate) -> None:
    estate.add("T1")
    estate.node_repo.add_condition(Condition(node_id="T1", needs="x", command="true"))
    estate.cache.put_condition("T1", 1, "true", 0)

    body = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]

    assert body["conditions"] == [
        {"idx": 1, "needs": "x", "command": "true", "stage": "claim", "last_result": 0}
    ]


def test_build_bodies_reads_no_result_once_the_conditions_command_changed(estate: Estate) -> None:
    estate.add("T1")
    estate.node_repo.add_condition(Condition(node_id="T1", needs="x", command="true"))
    estate.cache.put_condition("T1", 1, "false", 1)

    body = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]

    assert body["conditions"][0]["last_result"] is None


def test_build_bodies_skips_an_id_the_snapshot_does_not_carry(estate: Estate) -> None:
    estate.add("T1")

    bodies = build_bodies(estate.view(), ["T1", "GHOST"], repos=estate.repos())

    assert set(bodies) == {"T1"}


class _CountingConnection:
    """Forwards every call to the real connection except `execute`, which it also tallies --
    `sqlite3.Connection` itself refuses attribute assignment, so counting wraps the connection
    instead of patching it."""

    def __init__(self, conn: sqlite3.Connection, calls: dict[str, int]) -> None:
        self._conn = conn
        self._calls = calls

    def execute(self, *args: Any, **kwargs: Any) -> sqlite3.Cursor:
        self._calls["n"] += 1
        return self._conn.execute(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


def test_build_bodies_issues_the_same_statement_count_for_200_ids_as_for_2(
    estate: Estate, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = [f"T{i}" for i in range(200)]
    for node_id in ids:
        estate.add(node_id)
    view = estate.view()
    repos = estate.repos()
    calls = {"n": 0}
    db_mgr = estate.node_repo.db
    real_state_conn = db_mgr.get_state_connection
    real_cache_conn = db_mgr.get_cache_connection
    real_ledger_conn = db_mgr.get_ledger_connection

    @contextmanager
    def counting_state_conn() -> Any:
        with real_state_conn() as conn:
            yield _CountingConnection(conn, calls)

    @contextmanager
    def counting_cache_conn() -> Any:
        with real_cache_conn() as conn:
            yield _CountingConnection(conn, calls)

    monkeypatch.setattr(db_mgr, "get_state_connection", counting_state_conn)

    @contextmanager
    def counting_ledger_conn() -> Any:
        with real_ledger_conn() as conn:
            yield _CountingConnection(conn, calls)

    monkeypatch.setattr(db_mgr, "get_cache_connection", counting_cache_conn)
    monkeypatch.setattr(db_mgr, "get_ledger_connection", counting_ledger_conn)

    calls["n"] = 0
    build_bodies(view, ids[:2], repos=repos)
    few = calls["n"]

    calls["n"] = 0
    build_bodies(view, ids, repos=repos)
    many = calls["n"]

    assert many == few > 0


def _body(sections: list[dict[str, Any]], **parts: Any) -> dict[str, Any]:
    body = {
        "node": {"id": "T1"},
        "display": "READY",
        "phase": "QUEUED",
        "dependency_details": [],
        "dependent_details": [],
        "verifications": [],
        "conditions": [],
        "findings": [],
        "jobs": [],
        "lease": None,
        "sections": sections,
    }
    body.update(parts)
    return body


def test_body_items_is_empty_for_an_unchanged_body() -> None:
    body = _body([{"key": "a", "header": "H", "content": "c", "ordinal": 1}])

    assert body_items("T1", body, body) == []


def test_body_items_with_no_prior_body_reports_every_section_and_part() -> None:
    body = _body([{"key": "a", "header": "H", "content": "c", "ordinal": 1}])

    items = body_items("T1", None, body)

    assert {
        "op": "section",
        "id": "T1",
        "key": "a",
        "section": {"header": "H", "content": "c", "ordinal": 1},
    } in items
    assert sum(1 for i in items if i["op"] == "section") == 1
    assert {i["part"] for i in items if i["op"] == "body"} == {
        "node",
        "display",
        "phase",
        "dependency_details",
        "dependent_details",
        "verifications",
        "conditions",
        "findings",
        "notes",
        "decisions",
        "steps",
        "jobs",
        "lease",
        "wait_cycle",
    }


def test_body_items_reports_an_added_a_changed_and_a_removed_section_each_once() -> None:
    old = _body(
        [
            {"key": "keep", "header": "H", "content": "same", "ordinal": 1},
            {"key": "gone", "header": "H", "content": "bye", "ordinal": 2},
            {"key": "changed", "header": "H", "content": "before", "ordinal": 3},
        ]
    )
    new = _body(
        [
            {"key": "keep", "header": "H", "content": "same", "ordinal": 1},
            {"key": "changed", "header": "H", "content": "after", "ordinal": 3},
            {"key": "new", "header": "H", "content": "hi", "ordinal": 4},
        ]
    )

    items = [i for i in body_items("T1", old, new) if i["op"] == "section"]

    assert {i["key"] for i in items} == {"gone", "changed", "new"}
    gone = next(i for i in items if i["key"] == "gone")
    assert gone["section"] is None
    changed = next(i for i in items if i["key"] == "changed")
    assert changed["section"] == {"header": "H", "content": "after", "ordinal": 3}


def test_body_items_reports_one_item_for_a_changed_part() -> None:
    old = _body([], lease={"agent_id": "a"})
    new = _body([], lease={"agent_id": "b"})

    items = body_items("T1", old, new)

    assert items == [{"op": "body", "id": "T1", "part": "lease", "value": {"agent_id": "b"}}]


def test_build_bodies_carries_each_nodes_own_steps_from_the_ledger(estate: Estate) -> None:
    estate.add("T1")
    estate.add("T2")
    ledger = LedgerRepository(estate.node_repo.db)
    for target, command, payload in (
        ("T1", "task start", {"action": "review", "agent": "r1", "from": "IMPLEMENTED"}),
        ("T2", "task start", {"action": "implement", "agent": "i2", "from": "READY"}),
        ("T1", "finding add", {"number": 1, "severity": "blocking"}),
        ("T1", "task review", {"event": "reject", "from": "REVIEWING", "to": "REVIEWED"}),
    ):
        ledger._insert(
            LedgerEvent(actor_id=target, command=command, target_id=target, payload=payload)
        )

    bodies = build_bodies(estate.view(), ["T1", "T2"], repos=estate.repos())

    [review] = bodies["T1"]["steps"]
    assert (review["agent"], review["round"], review["to"]) == ("r1", 1, "REVIEWED")
    assert review["items"] == [{"kind": "raised", "number": 1, "severity": "blocking"}]
    assert [(s["agent"], s["ended"]) for s in bodies["T2"]["steps"]] == [("i2", None)]
    assert ledger.events_of(["T1"]).keys() == {"T1"}


def test_a_body_over_the_archive_carries_a_prefixed_step_ids_and_a_hot_one_h(
    estate: Estate, tmp_path: Path
) -> None:
    estate.add(
        "S", NodeKind.SPEC, status=Status.COMPLETED, created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    estate.add("T1", parent="S", status=Status.COMPLETED)
    ledger = LedgerRepository(estate.node_repo.db)
    for command, payload in (
        ("task start", {"action": "implement", "agent": "i1", "from": "READY"}),
        ("task complete", {"event": "complete", "from": "IMPLEMENTING", "to": "IMPLEMENTED"}),
    ):
        ledger._insert(LedgerEvent(actor_id="i1", command=command, target_id="T1", payload=payload))
    [hot] = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]["steps"]
    hot_start = ledger.events_of(["T1"])["T1"][0].id

    archive_spec(tmp_path, "S")
    view, repos = stores = archive_stores(tmp_path, estate.cache, 300, estate.assets_dir)
    try:
        [cold] = build_bodies(view, ["T1"], repos=repos)["T1"]["steps"]
    finally:
        close_stores(stores)

    assert hot["start_id"] == f"h{hot_start}"
    assert cold["start_id"].startswith("a")
    assert cold["end_id"].startswith("a")


def test_each_verification_carries_its_rows_latest_result_or_none(estate: Estate) -> None:
    estate.add("T1")
    rows = []
    for target in ("a.py", "b.py"):
        row = NodeVerification(
            node_id="T1", verification_type=VerificationType.FILE_EXISTS, target_path=target
        )
        estate.node_repo.add_verification(row)
        rows.append(row)

    def result(passed: bool, hour: int) -> VerificationRecord:
        return VerificationRecord(
            node_id="T1",
            row_key=rows[0].row_key,
            commit_sha=f"{hour:040x}",
            on_own_branch=passed,
            passed=passed,
            timed_out=False,
            ran_at=datetime(2026, 12, 1, hour, tzinfo=UTC),
            ran_by="cli",
            started_at=datetime(2026, 12, 1, hour, 0, 5, tzinfo=UTC),
            seconds=4.2,
        )

    estate.node_repo.add_verification_results([result(False, 9), result(True, 10)])

    ran, never = build_bodies(estate.view(), ["T1"], repos=estate.repos())["T1"]["verifications"]

    assert ran["last"] == {
        "commit_sha": f"{10:040x}",
        "on_own_branch": True,
        "passed": True,
        "timed_out": False,
        "ran_at": "2026-12-01T10:00:00Z",
        "ran_by": "cli",
        "started_at": "2026-12-01T10:00:05Z",
        "seconds": 4.2,
    }
    assert never["last"] is None


# Every table that holds a node's records, and the body part the web draws them from. A table
# added without a part here fails, so a record a step newly writes cannot go unseen.
_PART_OF_TABLE = {
    "nodes": "node",
    "node_sections": "sections",
    "node_relations": "dependency_details",
    "node_verifications": "verifications",
    "verification_results": "verifications",
    "node_conditions": "conditions",
    "condition_results": "conditions",
    "node_findings": "findings",
    "node_notes": "notes",
    "ledger_events": "steps",
    "jobs": "jobs",
    "leases": "lease",
}
# Search indexes over the records above, the file locks a lease holds while its step runs, and
# the reservation a discovery holds until the claim.
_NOT_RECORDS = {"nodes_fts", "vec_nodes", "index_state", "file_locks", "reservations"}
_NODE_KEYS = {"node_id", "task_id", "source_id", "target_id"}


def test_every_table_holding_a_nodes_records_has_a_body_part(estate: Estate) -> None:
    db = estate.node_repo.db
    found = set()
    for connect in (db.get_state_connection, db.get_cache_connection, db.get_ledger_connection):
        with connect() as conn:
            names = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            for (name,) in names:
                columns = {r[1] for r in conn.execute(f"PRAGMA table_info('{name}')")}
                if name == "nodes" or columns & _NODE_KEYS:
                    found.add(name)

    assert found - _NOT_RECORDS == set(_PART_OF_TABLE)
    assert set(_PART_OF_TABLE.values()) <= {*_BODY_PARTS, "sections"}


def test_build_bodies_carries_a_nodes_investigation_count_and_where_it_resumes(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    for args in (
        ["init"],
        ["spec", "add", "Spec", "--slug", "S1"],
        ["plan", "add", "Plan", "--spec", "S1", "--slug", "P1"],
        ["task", "add", "Task", "--plan", "S1-P1", "--slug", "T1"],
    ):
        assert runner.invoke(app, [*args, "-C", str(tmp_path)]).exit_code == 0
    task = {"id": "S1-P1-T1", "status": "FAILED", "investigations": 2, "resume_at": "REVIEWED"}
    seed_import(tmp_path, {"plans": [{"id": "S1-P1", "tasks": [task]}]})
    estate = closed_with_test(Estate(tmp_path))

    body = build_bodies(estate.view(), ["S1-P1-T1"], repos=estate.repos())["S1-P1-T1"]

    assert (body["node"]["investigations"], body["node"]["resume_at"]) == (2, "REVIEWED")


def test_build_bodies_carries_the_answered_decisions_a_node_and_its_ancestors_waited_on(
    tmp_path: Path,
) -> None:
    runner = CliRunner()
    for args in (
        ["init"],
        ["spec", "add", "Spec", "--slug", "S1"],
        ["plan", "add", "Plan", "--spec", "S1", "--slug", "P1"],
        ["task", "add", "Task", "--plan", "S1-P1", "--slug", "T1"],
        ["decision", "add", "Which plan?", "--option", "go|Go now|", "--blocks", "S1-P1"],
        ["decision", "add", "Land now?", "--option", "go|Go now|", "--blocks-landing", "S1-P1-T1"],
        ["decision", "add", "Still open?", "--blocks", "S1-P1-T1"],
    ):
        assert runner.invoke(app, [*args, "-C", str(tmp_path)]).exit_code == 0
    estate = closed_with_test(Estate(tmp_path))
    by_title = {n.title: n.id for n in estate.node_repo.list_nodes(kind=NodeKind.DECISION)}
    first, second = by_title["Which plan?"], by_title["Land now?"]
    for decision, note in ((first, "Cheaper."), (second, "Friday.")):
        args = ["decision", "answer", decision, "--option", "go", "--note", note]
        assert runner.invoke(app, [*args, "-C", str(tmp_path)]).exit_code == 0

    body = build_bodies(estate.view(), ["S1-P1-T1", "S1"], repos=estate.repos())

    assert {d["id"]: (d["note"], d["stage"]) for d in body["S1-P1-T1"]["decisions"]} == {
        first: ("Cheaper.", "claim"),
        second: ("Friday.", "landing"),
    }
    assert body["S1"]["decisions"] == []


def test_build_bodies_carries_the_ruling_a_decision_answered_through_the_cli_gave_a_finding(
    tmp_path: Path,
) -> None:
    runner = CliRunner()

    def tm(*args: str) -> str:
        done = runner.invoke(app, [*args, "-C", str(tmp_path)])
        assert done.exit_code == 0, done.output
        return done.stdout

    for args in (
        ["init"],
        ["spec", "add", "Spec", "--slug", "S1"],
        ["plan", "add", "Plan", "--spec", "S1", "--slug", "P1"],
        ["task", "add", "Task", "--plan", "S1-P1", "--slug", "T1"],
    ):
        tm(*args)
    finding = {"number": 1, "severity": "blocking", "at": "a.py:f", "breaks": "drops a row"}
    seed_import(
        tmp_path, {"plans": [{"id": "S1-P1", "tasks": [{"id": "S1-P1-T1", "findings": [finding]}]}]}
    )
    raised = tm(
        "decision", "add", "Does it stand?", "--findings", "S1-P1-T1#1",
        "--option", "drop|It does not|||dismissed",
    )  # fmt: skip
    decision = raised.split("Raised decision ")[1].split()[0]
    tm("decision", "answer", decision, "--option", "drop")
    estate = closed_with_test(Estate(tmp_path))

    body = build_bodies(estate.view(), ["S1-P1-T1"], repos=estate.repos())["S1-P1-T1"]

    assert [(f["state"], f["ruling"], f["ruled_by"]) for f in body["findings"]] == [
        ("closed", "dismissed", decision)
    ]
