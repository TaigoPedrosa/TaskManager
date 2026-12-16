import json
from pathlib import Path

import pytest
from import_seed import seed_import
from test_monitor_cli import Estate, world  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app

runner = CliRunner()


def _task(
    task_id: str, status: str, *paths: str, depends_on: tuple[str, ...] = ()
) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "status": status,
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
    monkeypatch.setattr("taskmanager.engine.discovery.released_waits", lambda _: {})


def tm(estate: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    assert result.exit_code == 0, result.output
    return result.stdout


def discover(estate: Path) -> dict[str, object]:
    parsed: dict[str, object] = json.loads(
        tm(estate, "wave", "discover", "--session", "s").splitlines()[0]
    )
    return parsed


def cycle_decision(estate: Path) -> dict[str, object]:
    listed = json.loads(tm(estate, "decision", "list", "--json"))
    ids = [d["id"] for d in listed if str(d["id"]).startswith("decision-wait-cycle-")]
    assert len(ids) == 1, ids
    shown: dict[str, object] = json.loads(tm(estate, "decision", "get", ids[0], "--json"))
    return shown


def two_waiters(estate: Path, big_priority: int, small_priority: int) -> None:
    holder = _task("A1", "IMPLEMENTED", "f", depends_on=("P1", "Q1"))
    seed_import(
        estate,
        _spec(
            "A",
            [
                holder,
                _task("P1", "READY", "f"),
                _task("P2", "READY", depends_on=("P1",)),
                _task("P3", "READY", depends_on=("P2",)),
                _task("Q1", "READY", "f"),
            ],
        ),
    )
    tm(estate, "task", "update", "P1", "--priority", str(big_priority))
    tm(estate, "task", "update", "Q1", "--priority", str(small_priority))


def test_the_waiter_that_sets_aside_the_fewest_tasks_is_proposed_over_a_lower_priority_one(
    estate: Path,
) -> None:
    two_waiters(estate, big_priority=40, small_priority=50)

    discover(estate)

    assert cycle_decision(estate)["decision"]["subject"] == "Q1"  # type: ignore[index]


def test_equal_closures_propose_the_lower_priority_then_the_smaller_id(estate: Path) -> None:
    holder = _task("A1", "IMPLEMENTED", "f", depends_on=("B1", "C1", "D1"))
    seed_import(
        estate,
        _spec(
            "A",
            [
                holder,
                _task("B1", "READY", "f"),
                _task("C1", "READY", "f"),
                _task("D1", "READY", "f"),
            ],
        ),
    )
    tm(estate, "task", "update", "B1", "--priority", "50")
    tm(estate, "task", "update", "C1", "--priority", "40")
    tm(estate, "task", "update", "D1", "--priority", "40")

    discover(estate)

    assert cycle_decision(estate)["decision"]["subject"] == "C1"  # type: ignore[index]


def test_the_context_counts_what_each_waiter_sets_aside_and_defer_takes_dependents_along(
    estate: Path,
) -> None:
    two_waiters(estate, big_priority=40, small_priority=50)

    discover(estate)

    shown = cycle_decision(estate)
    context = tm(estate, "section", "get", f"{shown['id']}:context")
    assert "\nP1 sets aside 4 tasks: A1, P1, P2, P3\nQ1 sets aside 2 tasks: A1, Q1" in context
    first = shown["decision"]["options"][0]  # type: ignore[index]
    assert first["key"] == "defer"
    assert first["label"] == "Defer Q1 and what waits on it"
    assert first["effect"] == "defer_with_dependents"
    assert first["description"] == (
        "it and every node that waits on it leave their containers' counts; "
        "reopen each once A1 lands"
    )


def test_deferring_the_waiter_defers_its_chain_and_a_dependent_in_another_spec(
    world: Estate,  # noqa: F811
) -> None:
    estate = world.root
    holder = _task("A1", "IMPLEMENTED", "f", depends_on=("B1",))
    seed_import(
        estate,
        _spec(
            "A",
            [
                holder,
                _task("B1", "READY", "f"),
                _task("B2", "READY", depends_on=("B1",)),
                _task("B3", "READY", depends_on=("B2",)),
            ],
        ),
    )
    seed_import(estate, _spec("X", [_task("X1", "READY", depends_on=("B1",))]))
    discover(estate)
    decision = str(cycle_decision(estate)["id"])

    tm(estate, "decision", "answer", decision, "--option", "defer")

    for node in ("A1", "B1", "B2", "B3", "X1"):
        assert json.loads(tm(estate, "task", "get", node, "--json"))["status"] == "DEFERRED"
    assert json.loads(tm(estate, "decision", "get", decision, "--json"))["status"] == "ANSWERED"
    listed = json.loads(tm(estate, "decision", "list", "--json"))
    assert [d["id"] for d in listed if d["status"] == "OPEN"] == []
    rows = [
        e
        for e in json.loads(tm(estate, "audit", "list", "--json", "-n", "500"))
        if e["command"] == "task defer"
    ]
    assert {r["target_id"] for r in rows} == {"A1", "B1", "B2", "B3", "X1"}
    assert all(r["payload"]["decision"] == decision for r in rows)
    answered = [
        e
        for e in json.loads(tm(estate, "audit", "list", "--json", "-n", "500"))
        if e["command"] == "decision_answer"
    ]
    assert set(answered[0]["payload"]["affected"]) >= {"A1", "B1", "B2", "B3", "X1"}
    result = world.run("--after", "0", "--spec", "X")
    assert "task defer X1" in result.stdout, result.stdout
    assert discover(estate)["cycles"] == {}
