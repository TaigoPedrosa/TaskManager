import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from support.closing import closed_with_test
from typer.testing import CliRunner

from integration.flow_estate import initialised, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.core.models import Job, JobPhase, PhasePart
from taskmanager.core.status import JobKind, JobState
from taskmanager.db.job_repo import JobRepository
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations

runner = CliRunner()
START = datetime(2026, 1, 1, tzinfo=UTC)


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
        step="verify",
        worktree="/gone",
        pid=123,
        heartbeat=start + timedelta(minutes=5),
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
                        name="gate_base", started_at=start, seconds=7.5, ok=True, served="cached"
                    )
                ],
            )
        ],
    )


def seeded(root: Path) -> None:
    initialised(root)
    ops = closed_with_test(create_container(root)).get(Operations)
    spec = ops.add_spec("S", slug="S")
    plan = ops.add_plan("P", spec, slug="P")
    ops.add_task("T", plan, slug="T")
    jobs = closed_with_test(create_container(root)).get(JobRepository)
    jobs.create(landing("S-P-T", JobState.OWN_DEFECT, "land-first", 0))
    jobs.create(landing("S-P-T", JobState.SUCCEEDED, "land-second", 2))
    jobs.create(
        Job(id="land-live", kind=JobKind.MERGE, node_id="S-P-T", repo="core", target="main")
    )
    jobs.create(Job(id="sync-1", kind=JobKind.SYNC, node_id="S-P-T", repo="core", target="main"))


def task_doc(export: Path) -> dict[str, Any]:
    plan = json.loads((export / "S-P.json").read_text(encoding="utf-8"))
    return next(t for t in plan["plans"][0]["tasks"] if t["id"] == "S-P-T")


def test_export_writes_each_ended_landing_oldest_first_with_its_times_and_phases(
    tmp_path: Path,
) -> None:
    source, export = tmp_path / "source", tmp_path / "export"
    source.mkdir()
    seeded(source)

    tm("export", str(export), "-C", str(source))

    landings = task_doc(export)["landings"]
    assert [x["id"] for x in landings] == ["land-first", "land-second"]
    first = landings[0]
    assert (first["repo"], first["target"], first["state"]) == ("core", "main", "own_defect")
    assert (first["started_at"], first["ended_at"]) == (
        "2026-01-01T00:00:00+00:00",
        "2026-01-01T00:05:00+00:00",
    )
    assert first["heartbeat"] == "2026-01-01T00:05:00+00:00"
    assert first["phases"][0]["parts"][0]["served"] == "cached"
    assert "step" not in first and "worktree" not in first and "pid" not in first
    assert json.loads((export / "_format.json").read_text())["version"] == 9


def test_restore_writes_each_landing_back_with_its_times_marked_restored_and_never_a_fold_base(
    tmp_path: Path,
) -> None:
    source, fresh = tmp_path / "source", tmp_path / "fresh"
    first, second = tmp_path / "e1", tmp_path / "e2"
    source.mkdir()
    fresh.mkdir()
    seeded(source)
    tm("export", str(first), "-C", str(source))

    tm("restore", str(first), "-C", str(fresh))
    tm("export", str(second), "-C", str(fresh))

    jobs = closed_with_test(create_container(fresh)).get(JobRepository)
    restored = jobs.for_node("S-P-T")
    assert [j.id for j in restored] == ["land-first", "land-second"]
    kept = restored[1]
    want = landing("S-P-T", JobState.SUCCEEDED, "", 2)
    assert (kept.started_at, kept.ended_at) == (want.started_at, want.ended_at)
    assert kept.phases == want.phases
    assert kept.result == {"restored": True}
    assert (kept.step, kept.worktree, kept.pid) == (None, None, None)
    assert jobs.succeeded_land_jobs("S-P-T", "core") == []
    for name in ("S-P.json", "_spec-S.json"):
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_restore_of_an_export_from_before_landings_writes_none(tmp_path: Path) -> None:
    source, fresh, export = tmp_path / "source", tmp_path / "fresh", tmp_path / "export"
    source.mkdir()
    fresh.mkdir()
    seeded(source)
    tm("export", str(export), "-C", str(source))
    (export / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": 7}), encoding="utf-8"
    )
    for file in export.glob("*.json"):
        doc = json.loads(file.read_text(encoding="utf-8"))
        if "plans" in doc:
            for task in doc["plans"][0]["tasks"]:
                task.pop("landings")
            file.write_text(json.dumps(doc), encoding="utf-8")

    tm("restore", str(export), "-C", str(fresh))

    assert closed_with_test(create_container(fresh)).get(JobRepository).for_node("S-P-T") == []


def test_restore_refuses_a_landing_that_is_not_a_landing(tmp_path: Path) -> None:
    source, fresh, export = tmp_path / "source", tmp_path / "fresh", tmp_path / "export"
    source.mkdir()
    fresh.mkdir()
    seeded(source)
    tm("export", str(export), "-C", str(source))
    plan = json.loads((export / "S-P.json").read_text(encoding="utf-8"))
    plan["plans"][0]["tasks"][0]["landings"][0]["state"] = "adrift"
    (export / "S-P.json").write_text(json.dumps(plan), encoding="utf-8")

    out = tm("restore", str(export), "-C", str(fresh), code=1)

    assert "S-P-T's landings" in out


def test_import_outside_restore_refuses_landings_and_names_restore(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    initialised(root)
    document = tmp_path / "doc.json"
    document.write_text(
        json.dumps({"tasks": [{"id": "lone", "title": "lone", "landings": []}]}),
        encoding="utf-8",
    )

    out = tm("import", "-f", str(document), "-C", str(root), code=1)

    assert "task lone" in out
    assert "tm restore" in out
    assert closed_with_test(create_container(root)).get(JobRepository).for_node("lone") == []


def test_the_full_render_lists_each_landing_with_its_times_and_the_other_views_do_not(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    seeded(root)

    full = tm("render", "S-P-T", "-C", str(root))
    subagent = tm("render", "S-P-T", "--view", "subagent", "-C", str(root))
    summary = tm("render", "S-P-T", "--view", "summary", "-C", str(root))

    section = full.split("### Landings\n", 1)[1]
    lines = section.rstrip().splitlines()
    assert lines[0] == (
        "- `land-first` core → main, own_defect, started 2026-01-01T00:00:00+00:00, "
        "active 5m 00s, gate 8s, lock —, parked 0s"
    )
    assert lines[1].startswith("- `land-second` core → main, succeeded, started 2026-01-01T02:00")
    assert lines[2].startswith("- `land-live` core → main, running, started —, active —, gate —")
    assert len(lines) == 3
    assert "sync-1" not in full
    assert "### Landings" not in subagent and "### Landings" not in summary
