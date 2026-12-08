import hashlib
import json
from pathlib import Path

from support.repos import copy_repo
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _write(root: Path, document: dict[str, object]) -> Path:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _run(root: Path, document: dict[str, object], *flags: str):
    return runner.invoke(
        app, ["import", "-f", str(_write(root, document)), "-C", str(root), *flags]
    )


def _task(task_id: str, *depends_on: str, **frontmatter: object) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "depends_on": list(depends_on),
        "frontmatter": frontmatter,
    }


def _plan(plan_id: str, *tasks: dict[str, object], **extra: object) -> dict[str, object]:
    return {"id": plan_id, "title": plan_id, "tasks": list(tasks), **extra}


def _shape(out: str) -> list[str]:
    return [line for line in out.splitlines() if line.startswith("shape ")]


def _digest(root: Path) -> str:
    return hashlib.sha256((root / ".taskmanager" / "state.db").read_bytes()).hexdigest()


def _files(*paths: str) -> dict[str, object]:
    return {"declared_files": list(paths)}


def test_a_dry_run_prints_the_shape_and_leaves_state_db_byte_for_byte(estate: Path) -> None:
    document = {
        "spec": {"id": "S", "title": "S"},
        "plans": [_plan("S-P", _task("S-A"), _task("S-B", "S-A"))],
    }
    before = _digest(estate)

    result = _run(estate, document, "--dry-run")

    assert result.exit_code == 0, result.stderr
    assert "nothing written" in result.stdout
    assert "created: S, S-P, S-A, S-B" in result.stdout
    assert _shape(result.stdout) == ["shape S: depth 2; ready per level: 1, 1"]
    assert _digest(estate) == before
    shown = runner.invoke(app, ["task", "get", "S-A", "-C", str(estate)])
    assert shown.exit_code != 0


def test_a_dry_run_writes_no_ledger_row_and_a_real_import_after_it_still_lands(
    estate: Path,
) -> None:
    document = {"spec": {"id": "S", "title": "S"}, "plans": [_plan("S-P", _task("S-A"))]}
    audit = estate / ".taskmanager" / "audit.db"
    before = audit.read_bytes() if audit.exists() else b""

    assert _run(estate, document, "--dry-run").exit_code == 0

    assert (audit.read_bytes() if audit.exists() else b"") == before
    real = _run(estate, document)
    assert real.exit_code == 0, real.stderr
    assert "Imported" in real.stdout


def test_a_dry_run_refuses_what_a_real_import_refuses_and_writes_nothing(estate: Path) -> None:
    document = {"spec": {"id": "S", "title": "S"}, "plans": [_plan("S-P", _task("S-A", "S-NONE"))]}
    before = _digest(estate)

    dry = _run(estate, document, "--dry-run")
    real = _run(estate, document)

    assert dry.exit_code == real.exit_code == 1
    assert dry.stderr == real.stderr
    assert "unknown ids" in dry.stderr
    assert _digest(estate) == before


def test_two_tasks_sharing_a_declared_path_queue_behind_each_other(estate: Path) -> None:
    plan = _plan(
        "S-P",
        _task("S-A", **_files("src/shared.py")),
        _task("S-B", **_files("src/shared.py")),
        _task("S-C", **_files("src/other.py")),
    )

    out = _run(estate, {"spec": {"id": "S", "title": "S"}, "plans": [plan]}).stdout

    assert _shape(out) == ["shape S: depth 2; ready per level: 2, 1"]


def test_an_unlocked_file_shared_by_two_tasks_queues_nothing(estate: Path) -> None:
    plan = _plan(
        "S-P",
        _task("S-A", **_files("package.json")),
        _task("S-B", **_files("package.json")),
    )

    out = _run(estate, {"spec": {"id": "S", "title": "S"}, "plans": [plan]}).stdout

    assert _shape(out) == ["shape S: depth 1; ready per level: 2"]


def test_an_edge_to_a_merge_spec_task_waits_on_that_task_alone(estate: Path) -> None:
    first = {**_task("S-A"), "merge": "spec", "review": True, "fix": True}
    plans = [
        _plan("S-P1", first, _task("S-B", "S-A"), _task("S-E", "S-B")),
        _plan("S-P2", _task("S-C", "S-A")),
    ]

    out = _run(estate, {"spec": {"id": "S", "title": "S"}, "plans": plans}).stdout

    assert _shape(out) == ["shape S: depth 3; ready per level: 1, 2, 1"]


def test_migration_writers_take_turns_in_the_shape(estate: Path) -> None:
    copy_repo(estate.parent / "origins" / "api.git", estate / "api")
    writers = [
        {**_task(f"S-M{n}", **_files(f"db/migrations/00{n}.sql")), "target_repo": "api"}
        for n in (1, 2, 3)
    ]
    plan = _plan("S-P", *writers, {**_task("S-X", **_files("src/x.py")), "target_repo": "api"})

    out = _run(estate, {"spec": {"id": "S", "title": "S"}, "plans": [plan]}).stdout

    assert _shape(out) == ["shape S: depth 3; ready per level: 2, 1, 1"]
