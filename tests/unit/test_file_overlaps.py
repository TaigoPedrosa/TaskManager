import hashlib
import json
from pathlib import Path

import pytest
from import_seed import seed_import
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _run(root: Path, document: dict[str, object], *flags: str):
    path = root.parent / "doc.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return runner.invoke(app, ["import", "-f", str(path), "-C", str(root), *flags])


def _task(task_id: str, *paths: str) -> dict[str, object]:
    return {"id": task_id, "title": task_id, "frontmatter": {"declared_files": list(paths)}}


def _spec(spec_id: str, plan_tasks: list[dict[str, object]], merge_on: str | None = None) -> dict:
    spec: dict[str, object] = {"id": spec_id, "title": spec_id}
    if merge_on:
        spec["frontmatter"] = {"merge_on": merge_on}
    return {
        "spec": spec,
        "plans": [{"id": f"{spec_id}-P", "title": f"{spec_id}-P", "tasks": plan_tasks}],
    }


def _overlaps(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("overlap")]


def _seed_a(root: Path) -> None:
    assert _run(root, _spec("A", [_task("A1", "f"), _task("A2", "g")])).exit_code == 0


def test_a_task_sharing_a_file_with_another_spec_names_that_spec_and_where_they_meet(
    estate: Path,
) -> None:
    _seed_a(estate)

    result = _run(estate, _spec("B", [_task("B1", "f"), _task("B2", "g")]))

    assert result.exit_code == 0, result.stderr
    assert _overlaps(result.stdout) == [
        "overlap: B1 with A (A1; f): their edits meet when A lands",
        "overlap: B2 with A (A2; g): their edits meet when A lands",
    ]


def test_one_line_names_every_task_and_file_of_one_other_container(estate: Path) -> None:
    _seed_a(estate)

    result = _run(estate, _spec("B", [_task("B1", "f", "g")]))

    assert _overlaps(result.stdout) == [
        "overlap: B1 with A (A1, A2; f, g): their edits meet when A lands"
    ]


def test_siblings_of_one_plan_print_nothing(estate: Path) -> None:
    result = _run(estate, _spec("S", [_task("S1", "f"), _task("S2", "f")]))

    assert result.exit_code == 0, result.stderr
    assert _overlaps(result.stdout) == []


def test_a_container_on_another_target_prints_nothing(estate: Path) -> None:
    assert _run(estate, _spec("A", [_task("A1", "f")], merge_on="release/1.0")).exit_code == 0

    result = _run(estate, _spec("B", [_task("B1", "f")], merge_on="release/2.0"))

    assert result.exit_code == 0, result.stderr
    assert _overlaps(result.stdout) == []


def test_a_dry_run_prints_the_same_lines_and_writes_nothing(estate: Path) -> None:
    _seed_a(estate)
    document = _spec("B", [_task("B1", "f")])
    state = estate / ".taskmanager" / "state.db"
    before = hashlib.sha256(state.read_bytes()).hexdigest()

    result = _run(estate, document, "--dry-run")

    assert _overlaps(result.stdout) == ["overlap: B1 with A (A1; f): their edits meet when A lands"]
    assert hashlib.sha256(state.read_bytes()).hexdigest() == before


def test_a_failure_computing_the_lines_leaves_the_import_committed_and_exits_zero(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object) -> list[str]:
        raise RuntimeError("index gone")

    monkeypatch.setattr("taskmanager.cli.commands.import_.file_overlaps", boom)

    result = _run(estate, _spec("B", [_task("B1", "f")]))

    assert result.exit_code == 0
    assert "overlaps not computed: index gone" in result.stdout
    assert runner.invoke(app, ["task", "get", "B1", "-C", str(estate)]).exit_code == 0


def test_a_completed_task_of_another_spec_is_no_overlap(estate: Path) -> None:
    done = {**_task("A1", "f"), "status": "DONE"}
    seed_import(estate, _spec("A", [done]))

    result = _run(estate, _spec("B", [_task("B1", "f")]))

    assert result.exit_code == 0, result.stderr
    assert _overlaps(result.stdout) == []
