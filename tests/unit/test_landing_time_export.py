import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from integration.flow_estate import initialised, quick_tm  # noqa: F401
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Job, JobPhase, PhasePart
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations

runner = CliRunner()
START = datetime(2026, 1, 1, tzinfo=UTC)
NEW_COLUMNS = ("started_at", "ended_at", "phases_json")


def tm(*args: str, code: int = 0) -> str:
    res = runner.invoke(app, list(args))
    assert res.exit_code == code, res.output
    return res.output


def landing(node: str, state: JobState, ident: str, hours: int) -> Job:
    start = START + timedelta(hours=hours)
    return Job(
        id=ident,
        kind=JobKind.MERGE,
        node_id=node,
        repo="core",
        target="main",
        state=state,
        heartbeat=start + timedelta(minutes=6),
        started_at=start,
        ended_at=start + timedelta(minutes=5),
        phases=[
            JobPhase(
                step="gate",
                started_at=start,
                ended_at=start + timedelta(minutes=5),
                outcome=state.value,
                parts=[
                    PhasePart(
                        name="gate_tip",
                        started_at=start,
                        seconds=12.5,
                        ok=True,
                        timed_out=False,
                    ),
                    PhasePart(
                        name="gate_base",
                        started_at=start + timedelta(seconds=13),
                        seconds=7.5,
                        ok=True,
                        served="cached",
                    ),
                ],
            )
        ],
    )


def seeded(root: Path) -> str:
    initialised(root)
    ops = closed_with_test(create_container(root)).get(Operations)
    spec = ops.add_spec("S", slug="S")
    plan = ops.add_plan("P", spec, slug="P", review=False, fix=False)
    ops.add_task("T", plan, slug="T")
    jobs = closed_with_test(create_container(root)).get(JobRepository)
    jobs.create(landing("S-P-T", JobState.OWN_DEFECT, "land-first", 0))
    jobs.create(landing("S-P-T", JobState.SUCCEEDED, "land-second", 2))
    return spec


def test_export_then_restore_keeps_each_landings_times_heartbeat_and_phases_and_marks_it_restored(
    tmp_path: Path,
) -> None:
    source, fresh, export = tmp_path / "source", tmp_path / "fresh", tmp_path / "export"
    source.mkdir()
    fresh.mkdir()
    seeded(source)

    tm("export", str(export), "-C", str(source))
    tm("restore", str(export), "-C", str(fresh))

    restored = closed_with_test(create_container(fresh)).get(JobRepository).for_node("S-P-T")
    assert [j.id for j in restored] == ["land-first", "land-second"]
    for kept, want in zip(
        restored,
        (
            landing("S-P-T", JobState.OWN_DEFECT, "", 0),
            landing("S-P-T", JobState.SUCCEEDED, "", 2),
        ),
        strict=True,
    ):
        assert kept.state == want.state
        assert (kept.started_at, kept.ended_at, kept.heartbeat) == (
            want.started_at,
            want.ended_at,
            want.heartbeat,
        )
        assert kept.phases == want.phases
        assert kept.result == {"restored": True}
        assert (kept.step, kept.worktree, kept.pid) == (None, None, None)


def test_import_of_landings_is_refused_naming_restore(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    initialised(root)
    document = tmp_path / "doc.json"
    document.write_text(
        json.dumps({"tasks": [{"id": "lone", "title": "lone", "landings": []}]}),
        encoding="utf-8",
    )

    out = tm("import", "-f", str(document), "-C", str(root), code=1)

    assert "tm restore" in out
    assert closed_with_test(create_container(root)).get(JobRepository).for_node("lone") == []


def landings_in(archive: Path) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(archive)) as conn:
        return conn.execute(
            "SELECT id, started_at, ended_at, phases_json FROM jobs ORDER BY id"
        ).fetchall()


def test_an_archive_exported_before_the_new_columns_restores_its_jobs_with_null_times(
    tmp_path: Path,
) -> None:
    source, fresh, export = tmp_path / "source", tmp_path / "fresh", tmp_path / "export"
    source.mkdir()
    fresh.mkdir()
    spec = seeded(source)
    tm("task", "abandon", "S-P-T", "--note", "dropped", "-C", str(source))
    tm("spec", "archive", spec, "-C", str(source))
    tm("export", str(export), "-C", str(source))
    assert [row[0] for row in landings_in(export / "archive.db") if row[1]] == [
        "land-first",
        "land-second",
    ]
    with closing(sqlite3.connect(export / "archive.db")) as conn, conn:
        for column in NEW_COLUMNS:
            conn.execute(f"ALTER TABLE jobs DROP COLUMN {column}")

    tm("restore", str(export), "-C", str(fresh))

    assert landings_in(fresh / ".taskmanager" / "archive.db") == [
        ("land-first", None, None, "[]"),
        ("land-second", None, None, "[]"),
    ]
