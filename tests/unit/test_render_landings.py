from datetime import UTC, datetime, timedelta
from pathlib import Path

from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, RelationType
from taskmanager.core.models import Job, JobPhase, LedgerEvent, Node, NodeRelation, PhasePart
from taskmanager.core.status import JobKind, JobState, Status
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.job_repo import JobRepository
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository

runner = CliRunner()
START = datetime(2026, 1, 1, 10, tzinfo=UTC)


def tm(root: Path, *args: str) -> str:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res.output


def landing(node: str, ident: str, state: JobState) -> Job:
    return Job(
        id=ident,
        kind=JobKind.LAND,
        node_id=node,
        repo="core",
        target="main",
        state=state,
        heartbeat=START + timedelta(minutes=5),
        started_at=START,
        ended_at=START + timedelta(minutes=5),
        phases=[
            JobPhase(
                step="gate",
                started_at=START,
                ended_at=START + timedelta(minutes=5),
                outcome=state.value,
                parts=[
                    PhasePart(name="gate_tip", started_at=START, seconds=90.0, ok=True),
                    PhasePart(name="gate_base", started_at=START, seconds=30.0, ok=True),
                    PhasePart(name="lock_wait", started_at=START, seconds=10.0, ok=True),
                ],
            )
        ],
    )


def tree(db: DatabaseManager, spec: str, status: Status) -> str:
    nodes = NodeRepository(db)
    parent: str | None = None
    for node_id, kind in (
        (spec, NodeKind.SPEC),
        (f"{spec}-P", NodeKind.PLAN),
        (f"{spec}-P-T", NodeKind.TASK),
    ):
        nodes.save_node(Node(id=node_id, kind=kind, title=node_id, status=status))
        if parent is not None:
            nodes.add_relation(
                NodeRelation(
                    source_id=parent, target_id=node_id, relation_type=RelationType.CONTAINS
                )
            )
        parent = node_id
    return f"{spec}-P-T"


def test_render_lists_a_landing_with_its_id_and_its_times(estate: Path) -> None:
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    task = tree(db, "HOT", Status.READY)
    jobs = JobRepository(db)
    jobs.create(landing(task, "land-hot", JobState.SUCCEEDED))
    jobs.create(Job(id="sync-hot", kind=JobKind.SYNC, node_id=task, repo="core", target="main"))

    out = tm(estate, "render", task)

    section = out.split("### Landings\n", 1)[1]
    line = section.splitlines()[0]
    assert "`land-hot` core → main, succeeded, started 2026-01-01T10:00:00+00:00" in line
    assert "active 5m" in line
    assert "gate 2m" in line
    assert "lock 10s" in line
    assert "sync-hot" not in out


def test_render_archived_reads_the_landing_of_an_archived_node(estate: Path) -> None:
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    task = tree(db, "OLD", Status.COMPLETED)
    LedgerRepository(db).append(
        LedgerEvent(
            timestamp=datetime.now(tz=UTC) - timedelta(days=4),
            actor_id="tm",
            command="rollup",
            target_id="OLD",
            payload={"from": "READY", "to": "COMPLETED"},
        )
    )
    JobRepository(db).create(landing(task, "land-old", JobState.SUCCEEDED))
    tm(estate, "spec", "archive", "OLD")

    hot = runner.invoke(app, ["render", task, "-C", str(estate)])
    archived = tm(estate, "render", task, "--archived")

    assert "land-old" not in hot.output
    assert "`land-old` core → main, succeeded, started 2026-01-01T10:00:00+00:00" in archived
    assert "gate 2m" in archived


def test_render_prints_no_landings_section_for_a_node_with_no_landing(estate: Path) -> None:
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    task = tree(db, "NONE", Status.READY)

    assert "### Landings" not in tm(estate, "render", task)
