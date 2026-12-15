"""Export writes the lifecycle format with its marker; restore reads only that format."""

import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from support.closing import closed_with_test
from typer.testing import CliRunner

from integration.flow_estate import copied, initialised, quick_tm  # noqa: F401
from taskmanager.cli.commands.restore import EXPORT_FORMATS_MERGE_MAIN
from taskmanager.cli.common import EXPORT_FORMAT
from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import ConditionStage, Merge
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.di.container import create_container
from taskmanager.engine.archive import archive_schedule
from taskmanager.engine.operations import Operations
from taskmanager.engine.operations.core import MERGE_REFUSAL
from taskmanager.renderers.importers import BulkImporter

runner = CliRunner()
CHECK = "curl -fsS https://staging.example/health"


def seeded(root: Path) -> None:
    initialised(root)
    for repo in ("api", "web"):
        (root / repo / ".git").mkdir(parents=True)
    ops = closed_with_test(create_container(root)).get(Operations)
    spec = ops.add_spec("S", slug="S1", review=False, fix=False)
    plan = ops.add_plan("P", spec, slug="P1", review=True, fix=True, merge=Merge.SPEC)
    a = ops.add_task("a", plan, slug="a", merge=Merge.PARENT, requires=["figma"])
    # b depends on a, which only reaches its target once the plan lands; b must land through the
    # plan too, or that dependency and b's own containment close a cycle.
    ops.add_task("b", plan, slug="b", merge=Merge.PARENT, depends_on=[a])
    ops.update_node(a, review=True)
    ops.update_node(plan, land_order=["api", "web"])
    ops.add_condition(a, "staging up", CHECK, ConditionStage.LANDING)


def test_export_writes_the_format_marker_flags_conditions_and_bare_dependencies(
    tmp_path: Path,
) -> None:
    seeded(tmp_path)
    out = tmp_path / "e"
    assert runner.invoke(app, ["export", str(out), "-C", str(tmp_path)]).exit_code == 0
    assert json.loads((out / "_format.json").read_text()) == EXPORT_FORMAT
    plan = json.loads((out / "S1-P1.json").read_text())["plans"][0]
    a, b = plan["tasks"]
    assert (plan["status"], plan["review"], plan["fix"], plan["land_order"]) == (
        "READY",
        True,
        True,
        ["api", "web"],
    )
    assert (a["status"], a["review"], a["fix"], a["merge"], a["requires"]) == (
        "READY",
        True,
        False,
        "parent",
        ["figma"],
    )
    assert a["conditions"] == [{"needs": "staging up", "command": CHECK, "stage": "landing"}]
    assert b["depends_on"] == ["S1-P1-a"]


def test_restore_rebuilds_an_export_that_exports_byte_identically(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    seeded(source)
    assert runner.invoke(app, ["export", str(tmp_path / "e1"), "-C", str(source)]).exit_code == 0
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    res = runner.invoke(app, ["restore", str(tmp_path / "e1"), "-C", str(fresh)])
    assert res.exit_code == 0, res.output
    assert runner.invoke(app, ["export", str(tmp_path / "e2"), "-C", str(fresh)]).exit_code == 0
    for f in sorted((tmp_path / "e1").glob("*.json")):
        assert f.read_bytes() == (tmp_path / "e2" / f.name).read_bytes(), f.name


def test_restore_refuses_a_pre_lifecycle_export_and_writes_nothing(tmp_path: Path) -> None:
    old = tmp_path / "old"
    old.mkdir()
    (old / "S1-P1.json").write_text(
        json.dumps(
            {"spec": None, "plans": [{"id": "S1-P1", "title": "P", "status": "NOT_STARTED"}]}
        ),
        encoding="utf-8",
    )
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    res = runner.invoke(app, ["restore", str(old), "-C", str(fresh)])
    assert res.exit_code == 1
    # rich wraps at the console width, and the temp path's length decides where.
    message = " ".join(res.output.split())
    assert "v0.2.0" in message and "tm import" in message
    assert not (fresh / ".taskmanager").exists()


def test_tasks_a_spec_or_nothing_holds_export_and_restore_byte_identically(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    seeded(source)
    importer = closed_with_test(create_container(source)).get(BulkImporter)
    importer.import_dict(
        {"spec": {"id": "S2", "title": "T"}, "tasks": [{"id": "ST", "title": "t"}]}
    )
    importer.import_dict({"tasks": [{"id": "LONE", "title": "l", "depends_on": ["S1-P1-a"]}]})
    ops = closed_with_test(create_container(source)).get(Operations)
    ops.set_dependencies("S1-P1-b", ["ST"], [])

    e1, e2 = tmp_path / "e1", tmp_path / "e2"
    assert runner.invoke(app, ["export", str(e1), "-C", str(source)]).exit_code == 0
    spec = json.loads((e1 / "_spec-S2.json").read_text())
    assert [t["id"] for t in spec["tasks"]] == ["ST"]
    assert [t["id"] for t in json.loads((e1 / "_tasks.json").read_text())["tasks"]] == ["LONE"]

    fresh = tmp_path / "fresh"
    fresh.mkdir()
    res = runner.invoke(app, ["restore", str(e1), "-C", str(fresh)])
    assert res.exit_code == 0, res.output
    assert runner.invoke(app, ["export", str(e2), "-C", str(fresh)]).exit_code == 0
    assert sorted(f.name for f in e1.glob("*.json")) == sorted(f.name for f in e2.glob("*.json"))
    for f in sorted(e1.glob("*.json")):
        assert f.read_bytes() == (e2 / f.name).read_bytes(), f.name


def merge_main_export(tmp_path: Path, marker: dict[str, object]) -> tuple[Path, Path]:
    """An export of a spec, a plan, a lone task and a decision with every `merge: spec` written
    as `main`, the way a tm before the `spec` vocabulary exported them, under `marker`."""
    source = tmp_path / "source"
    source.mkdir()
    seeded(source)
    closed_with_test(create_container(source)).get(Operations).add_decision("Q?", slug="D1")
    importer = closed_with_test(create_container(source)).get(BulkImporter)
    importer.import_dict({"tasks": [{"id": "LONE", "title": "l"}]})
    current = tmp_path / "current"
    assert runner.invoke(app, ["export", str(current), "-C", str(source)]).exit_code == 0
    old = tmp_path / "old"
    old.mkdir()
    for f in current.glob("*.json"):
        (old / f.name).write_text(f.read_text().replace('"merge": "spec"', '"merge": "main"'))
    (old / "_format.json").write_text(json.dumps(marker))
    mains = {f.name: f.read_text().count('"merge": "main"') for f in old.glob("*.json")}
    assert mains == {
        "S1-P1.json": 1,
        "_decisions.json": 1,
        "_format.json": 0,
        "_spec-S1.json": 1,
        "_tasks.json": 1,
    }
    return current, old


@pytest.mark.parametrize("marker", EXPORT_FORMATS_MERGE_MAIN, ids=["version-1", "version-2"])
def test_restore_reads_merge_main_in_an_older_export_as_spec(
    tmp_path: Path, marker: dict[str, object]
) -> None:
    current, old = merge_main_export(tmp_path, marker)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    res = runner.invoke(app, ["restore", str(old), "-C", str(fresh)])

    assert res.exit_code == 0, res.output
    again = tmp_path / "again"
    assert runner.invoke(app, ["export", str(again), "-C", str(fresh)]).exit_code == 0
    for f in sorted(current.glob("*.json")):
        assert f.read_bytes() == (again / f.name).read_bytes(), f.name


def test_restore_refuses_merge_main_in_a_current_export_and_writes_nothing(
    tmp_path: Path,
) -> None:
    _, old = merge_main_export(tmp_path, EXPORT_FORMAT)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    res = runner.invoke(app, ["restore", str(old), "-C", str(fresh)])

    assert res.exit_code == 1
    # Rich wraps a long line at the terminal width.
    assert MERGE_REFUSAL in " ".join(res.output.split())
    assert (
        NodeRepository(closed_with_test(DatabaseManager(fresh / ".taskmanager"))).list_nodes() == []
    )


def completed_spec_export(directory: Path, version: int, completed_at: str | None) -> None:
    directory.mkdir()
    (directory / "_format.json").write_text(
        json.dumps({"format": "tm-lifecycle", "version": version})
    )
    spec: dict[str, object] = {"id": "OLD", "kind": "spec", "title": "OLD", "status": "COMPLETED"}
    if completed_at is not None:
        spec["completed_at"] = completed_at
    (directory / "_spec-OLD.json").write_text(json.dumps({"spec": spec}))


def archived_in(root: Path, now: datetime, hours: int = 72) -> frozenset[str]:
    db = closed_with_test(DatabaseManager(root / ".taskmanager"))
    nodes = NodeRepository(db)
    specs = nodes.list_nodes(kind=NodeKind.SPEC)
    return frozenset(archive_schedule(specs, LedgerRepository(db), now, hours).due)


def test_restore_keeps_a_completed_spec_s_completion_time_so_an_old_one_archives(
    tmp_path: Path,
) -> None:
    completed_at = "2026-01-02T03:04:05+00:00"
    completed_spec_export(tmp_path / "e1", 5, completed_at)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    res = runner.invoke(app, ["restore", str(tmp_path / "e1"), "-C", str(fresh)])

    assert res.exit_code == 0, res.output
    assert archived_in(fresh, datetime.fromisoformat(completed_at) + timedelta(hours=73)) == {"OLD"}
    assert archived_in(fresh, datetime.fromisoformat(completed_at) + timedelta(hours=71)) == set()
    assert runner.invoke(app, ["export", str(tmp_path / "e2"), "-C", str(fresh)]).exit_code == 0
    spec = json.loads((tmp_path / "e2" / "_spec-OLD.json").read_text())["spec"]
    assert spec["completed_at"] == completed_at


def test_restore_of_an_export_without_completion_times_counts_from_the_restore(
    tmp_path: Path,
) -> None:
    completed_spec_export(tmp_path / "e", 4, None)
    fresh = tmp_path / "fresh"
    fresh.mkdir()

    res = runner.invoke(app, ["restore", str(tmp_path / "e"), "-C", str(fresh)])

    assert res.exit_code == 0, res.output
    assert runner.invoke(app, ["export", str(tmp_path / "e2"), "-C", str(fresh)]).exit_code == 0
    spec = json.loads((tmp_path / "e2" / "_spec-OLD.json").read_text())["spec"]
    restored_at = datetime.fromisoformat(spec["completed_at"])
    # Later than any date an export of this version could carry.
    assert restored_at > datetime(2026, 1, 1, tzinfo=UTC)
    assert archived_in(fresh, restored_at + timedelta(hours=71)) == frozenset()
    assert archived_in(fresh, restored_at + timedelta(hours=73)) == {"OLD"}


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return done.stdout


def tm(root: Path, *args: str) -> tuple[int, str]:
    done = runner.invoke(app, [*args, "-C", str(root)])
    return done.exit_code, " ".join(done.output.split())


def repository(root: Path, *branches: str) -> None:
    root.mkdir(exist_ok=True)
    git(root, "init", "-b", "main")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "root")
    assert tm(root, "init")[0] == 0
    for branch in branches:
        git(root, "branch", branch)


def planned(root: Path, *plans: str) -> None:
    spec = {"id": "S", "title": "S", "target_repo": "."}
    docs = [
        {
            "id": plan,
            "title": plan,
            "target_repo": ".",
            "tasks": [{"id": f"{plan}-1", "title": "t", "target_repo": "."}],
        }
        for plan in plans
    ]
    source = root / "import.json"
    source.write_text(json.dumps({"spec": spec, "plans": docs}))
    assert tm(root, "import", "-f", str(source))[0] == 0
    source.unlink()


def reset(root: Path, node: str, status: str) -> None:
    code, output = tm(root, "task", "reset", node, "--to", status, "--note", "seed")
    assert code == 0, output


def source_estate(root: Path) -> None:
    repository(root, "tm/S", "tm/S-A", "tm/S-B", "tm/S-A-1", "tm/S-B-1")
    planned(root, "S-A", "S-B", "S-C")
    reset(root, "S-A-1", "COMPLETED")
    reset(root, "S-B-1", "COMPLETED")
    reset(root, "S-B", "IMPLEMENTED")


def target_estate(root: Path) -> None:
    repository(root, "tm/S-A-1")


def completed_spec_estate(root: Path) -> None:
    repository(root, "tm/S", "tm/S-A", "tm/S-A-1")
    planned(root, "S-A")
    reset(root, "S-A-1", "COMPLETED")
    reset(root, "S", "COMPLETED")


def exported_source(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    copied("restore-order-source", source_estate, source, base=False, prove=False)
    exported = tmp_path / "e1"
    assert tm(source, "export", str(exported))[0] == 0
    return exported


def status_of(root: Path, node: str) -> str:
    code, output = tm(root, "task", "get", node, "--json")
    assert code == 0, output
    return str(json.loads(output)["status"])


def test_restore_rebuilds_a_spec_whose_completed_plan_precedes_its_other_plans(
    tmp_path: Path,
) -> None:
    e1 = exported_source(tmp_path)
    target = tmp_path / "target"
    copied("restore-order-target", target_estate, target, base=False, prove=False)
    worktree = tmp_path / "worktree"
    git(target, "worktree", "add", str(worktree), "tm/S-A-1")

    code, output = tm(target, "restore", str(e1))

    assert code == 0, output
    assert {n: status_of(target, n) for n in ("S", "S-A", "S-B", "S-C")} == {
        "S": "READY",
        "S-A": "COMPLETED",
        "S-B": "IMPLEMENTED",
        "S-C": "READY",
    }
    assert {n: status_of(target, n) for n in ("S-A-1", "S-B-1", "S-C-1")} == {
        "S-A-1": "COMPLETED",
        "S-B-1": "COMPLETED",
        "S-C-1": "READY",
    }
    e2 = tmp_path / "e2"
    assert tm(target, "export", str(e2))[0] == 0
    assert sorted(f.name for f in e1.glob("*.json")) == sorted(f.name for f in e2.glob("*.json"))
    for f in sorted(e1.glob("*.json")):
        assert f.read_bytes() == (e2 / f.name).read_bytes(), f.name
    code, output = tm(target, "audit", "list", "--json")
    assert code == 0, output
    assert "rollup" not in output
    assert not worktree.exists()
    assert "tm/S-A-1" in git(target, "branch", "--list", "tm/S-A-1")
    code, output = tm(target, "task", "add", "late", "--plan", "S-A")
    assert code == 1
    assert "S-A is COMPLETED; reopen S-A first, or file a new plan instead" in output


def test_restore_refuses_a_plan_under_a_spec_the_root_held_completed_before_it(
    tmp_path: Path,
) -> None:
    e1 = exported_source(tmp_path)
    target = tmp_path / "target"
    copied("restore-order-completed", completed_spec_estate, target, base=False, prove=False)

    code, output = tm(target, "restore", str(e1))

    assert code == 1
    assert "S-B: S is COMPLETED; reopen S first, or file a new plan instead" in output
    assert tm(target, "task", "get", "S-B")[0] != 0


def test_restore_refuses_an_export_file_that_is_not_a_mapping(tmp_path: Path) -> None:
    export = tmp_path / "e"
    export.mkdir()
    (export / "_format.json").write_text(json.dumps(EXPORT_FORMAT))
    (export / "X.json").write_text("[]")
    fresh = initialised(tmp_path / "fresh")

    code, output = tm(fresh, "restore", str(export))

    assert code == 1
    assert (
        f"import refused, nothing written: {export / 'X.json'}: the document is not a mapping"
        in output
    )
    assert (
        NodeRepository(closed_with_test(DatabaseManager(fresh / ".taskmanager"))).list_nodes() == []
    )
