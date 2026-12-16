"""A file-wait knot between two specs is cleared by one defer answer, and a monitor that names no
spec reports every node the answer moved."""

import json
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app

# The harness sits beside the unit tests, with no __init__.py: importable only once its directory
# is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from import_seed import seed_import
from test_monitor_cli import Estate, world  # noqa: F401

runner = CliRunner()


def _task(
    task_id: str, status: str, *paths: str, depends_on: tuple[str, ...] = ()
) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "status": status,
        "merge": "spec",
        "review": True,
        "fix": True,
        "frontmatter": {"declared_files": list(paths)},
        "depends_on": list(depends_on),
    }


def _spec(spec_id: str, tasks: list[dict[str, object]]) -> dict[str, object]:
    return {
        "spec": {"id": spec_id, "title": spec_id},
        "plans": [{"id": f"{spec_id}-P", "title": f"{spec_id}-P", "tasks": tasks}],
    }


@pytest.fixture(autouse=True)
def unbroken(monkeypatch: pytest.MonkeyPatch) -> None:
    """The CLI keeps edges acyclic, so a knot with no released hold can only be written by hand."""
    monkeypatch.setattr("taskmanager.engine.discovery.released_waits", lambda _: {})


def _tm(estate: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _discover(estate: Path) -> dict[str, object]:
    parsed: dict[str, object] = json.loads(
        _tm(estate, "wave", "discover", "--session", "d").splitlines()[0]
    )
    return parsed


def _decisions(estate: Path) -> list[dict[str, object]]:
    listed: list[dict[str, object]] = json.loads(_tm(estate, "decision", "list", "--json"))
    return listed


def test_one_defer_answer_clears_a_two_spec_knot_and_a_whole_estate_monitor_reports_it(
    world: Estate,  # noqa: F811
) -> None:
    estate = world.root
    seed_import(
        estate,
        _spec("B", [_task("B1", "READY", "f"), _task("B2", "READY", depends_on=("B1",))]),
    )
    seed_import(
        estate,
        _spec(
            "A",
            [
                _task("A1", "IMPLEMENTED", "f", depends_on=("B1", "A2")),
                _task("A2", "READY", "f"),
                _task("A3", "READY", depends_on=("A2",)),
                _task("A4", "READY", depends_on=("A3",)),
                _task("A5", "READY", depends_on=("A4",)),
            ],
        ),
    )

    payload = _discover(estate)

    assert len(payload["cycles"]) == 1  # type: ignore[arg-type]
    open_now = [d for d in _decisions(estate) if d["status"] == "OPEN"]
    assert len(open_now) == 1
    decision = str(open_now[0]["id"])
    shown = json.loads(_tm(estate, "decision", "get", decision, "--json"))
    assert shown["decision"]["subject"] == "B1"
    assert shown["blocked_tasks"] == ["B1"]

    started = world.run("--session", "S", "--spec", "A")
    assert started.exit_code == 0, started.output
    cursor = world.stored("S")["after"]

    _tm(estate, "decision", "answer", decision, "--option", "defer")

    for node in ("A1", "B1", "B2"):
        assert json.loads(_tm(estate, "task", "get", node, "--json"))["status"] == "DEFERRED"
    for node in ("A2", "A3", "A4", "A5"):
        assert json.loads(_tm(estate, "task", "get", node, "--json"))["status"] == "READY"
    assert _discover(estate)["cycles"] == {}
    assert [d["id"] for d in _decisions(estate) if d["status"] == "OPEN"] == []

    reported = world.run("--session", "S")

    assert reported.exit_code == 0, reported.output
    lines = reported.stdout.splitlines()
    assert any(line.startswith("decision_answer ") and decision in line for line in lines)
    deferred = {line.split()[2] for line in lines if line.startswith("task defer ")}
    assert deferred == {"A1", "B1", "B2"}
    assert world.stored("S")["after"] > cursor  # type: ignore[operator]
