import json
from pathlib import Path

from import_seed import seed_import
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _import(root: Path, document: dict[str, object]) -> str:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    result = runner.invoke(app, ["import", "-f", str(path), "-C", str(root)])
    assert result.exit_code == 0, result.stderr
    return result.stdout


def _task(task_id: str, *depends_on: str) -> dict[str, object]:
    return {"id": task_id, "title": task_id, "depends_on": list(depends_on)}


def _plan(plan_id: str, *tasks: dict[str, object], depends_on: list[str] | None = None) -> dict:
    return {"id": plan_id, "title": plan_id, "tasks": list(tasks), "depends_on": depends_on or []}


def _shape(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith(("shape ", "crosses plans"))]


def test_an_edge_to_a_task_under_another_plan_holds_that_whole_plan(estate: Path) -> None:
    root = estate
    plans = [
        _plan("S-P1", _task("S-A"), _task("S-B", "S-A"), _task("S-E", "S-B")),
        _plan("S-P2", _task("S-C", "S-B"), _task("S-D")),
    ]

    out = _import(root, {"spec": {"id": "S", "title": "S"}, "plans": plans})

    # Level 1: A, D. Level 2: B. Level 3: E. Level 4: C, which waits on all of P1 (A, B, E), so
    # E's level decides it, not B's.
    assert _shape(out) == [
        "shape S: depth 4; ready per level: 2, 1, 1, 1",
        "crosses plans: S-C waits on all of S-P1 through S-B",
    ]


def test_the_same_tasks_under_one_plan_cross_nothing_and_follow_the_edge_alone(
    estate: Path,
) -> None:
    root = estate
    plan = _plan("S-P", _task("S-A"), _task("S-B", "S-A"), _task("S-C", "S-B"), _task("S-D"))

    out = _import(root, {"spec": {"id": "S", "title": "S"}, "plans": [plan]})

    assert _shape(out) == ["shape S: depth 3; ready per level: 2, 1, 1"]


def test_an_edge_on_a_plan_holds_every_task_under_it_for_the_tasks_beneath_the_edge_owner(
    estate: Path,
) -> None:
    root = estate
    plans = [
        _plan("S-P1", _task("S-A"), _task("S-B", "S-A")),
        _plan("S-P2", _task("S-C"), _task("S-D"), depends_on=["S-P1"]),
    ]

    out = _import(root, {"spec": {"id": "S", "title": "S"}, "plans": plans})

    assert _shape(out) == ["shape S: depth 3; ready per level: 1, 1, 2"]


def test_completed_and_set_aside_tasks_are_left_out_and_an_empty_document_prints_no_shape(
    estate: Path,
) -> None:
    root = estate
    assert _shape(_import(root, {"spec": {"id": "S", "title": "S"}})) == []

    done = {**_task("S-A"), "status": "COMPLETED"}
    dropped = {**_task("S-X"), "status": "ABANDONED"}
    seed_import(root, {"spec": {"id": "S", "title": "S"}, "plans": [_plan("S-P", done, dropped)]})
    plan = {"id": "S-P", "tasks": [_task("S-B", "S-A", "S-X"), _task("S-C", "S-B")]}
    out = _import(root, {"spec": {"id": "S"}, "plans": [plan]})

    assert _shape(out) == ["shape S: depth 2; ready per level: 1, 1"]


def _keyed(task_id: str, **lists: list[str]) -> dict[str, object]:
    return {**_task(task_id), "frontmatter": lists}


def test_two_tasks_whose_keys_conflict_take_two_levels_and_two_sharing_one_take_one(
    estate: Path,
) -> None:
    plan = _plan(
        "S-P",
        _keyed("S-A", declared_files=["f.py::Config"]),
        _keyed("S-B", declared_files=["f.py::Config.load"]),
        _keyed("S-C", shared_files=["g.py::Store"]),
        _keyed("S-D", shared_files=["g.py::Store"]),
    )

    out = _import(estate, {"spec": {"id": "S", "title": "S"}, "plans": [plan]})

    assert _shape(out) == ["shape S: depth 2; ready per level: 3, 1"]
