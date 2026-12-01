import json
from pathlib import Path

from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _estate(tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    root.mkdir()
    assert runner.invoke(app, ["init", "-C", str(root)]).exit_code == 0
    return root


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


def test_an_edge_to_a_task_under_another_plan_holds_that_whole_plan(tmp_path: Path) -> None:
    root = _estate(tmp_path)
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
    tmp_path: Path,
) -> None:
    root = _estate(tmp_path)
    plan = _plan("S-P", _task("S-A"), _task("S-B", "S-A"), _task("S-C", "S-B"), _task("S-D"))

    out = _import(root, {"spec": {"id": "S", "title": "S"}, "plans": [plan]})

    assert _shape(out) == ["shape S: depth 3; ready per level: 2, 1, 1"]


def test_an_edge_on_a_plan_holds_every_task_under_it_for_the_tasks_beneath_the_edge_owner(
    tmp_path: Path,
) -> None:
    root = _estate(tmp_path)
    plans = [
        _plan("S-P1", _task("S-A"), _task("S-B", "S-A")),
        _plan("S-P2", _task("S-C"), _task("S-D"), depends_on=["S-P1"]),
    ]

    out = _import(root, {"spec": {"id": "S", "title": "S"}, "plans": plans})

    assert _shape(out) == ["shape S: depth 3; ready per level: 1, 1, 2"]


def test_completed_and_set_aside_tasks_are_left_out_and_an_empty_document_prints_no_shape(
    tmp_path: Path,
) -> None:
    root = _estate(tmp_path)
    assert _shape(_import(root, {"spec": {"id": "S", "title": "S"}})) == []

    done = {**_task("S-A"), "status": "COMPLETED"}
    dropped = {**_task("S-X"), "status": "ABANDONED"}
    plan = _plan("S-P", done, dropped, _task("S-B", "S-A", "S-X"), _task("S-C", "S-B"))
    out = _import(root, {"spec": {"id": "S"}, "plans": [plan]})

    assert _shape(out) == ["shape S: depth 2; ready per level: 1, 1"]
