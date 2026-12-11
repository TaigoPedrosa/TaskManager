import json
from pathlib import Path

import pytest
from import_seed import seed_import
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.operations import OperationError, Operations

runner = CliRunner()


def _task(task_id: str, status: str, *paths: str) -> dict[str, object]:
    return {
        "id": task_id,
        "title": task_id,
        "status": status,
        "frontmatter": {"declared_files": list(paths)},
    }


def _spec(spec_id: str, tasks: list[dict[str, object]]) -> dict[str, object]:
    return {
        "spec": {"id": spec_id, "title": spec_id},
        "plans": [{"id": f"{spec_id}-P", "title": f"{spec_id}-P", "tasks": tasks}],
    }


@pytest.fixture
def knot(estate: Path) -> Path:
    """A holds f and waits for g, B holds g and waits for f: A, A2, B and B1 wait on each other."""
    seed_import(estate, _spec("A", [_task("A1", "IMPLEMENTED", "f"), _task("A2", "READY", "g")]))
    seed_import(estate, _spec("B", [_task("B1", "READY", "f"), _task("B2", "IMPLEMENTED", "g")]))
    return estate


def tm(estate: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    assert result.exit_code == 0, result.output
    return result.stdout


def discover(estate: Path) -> dict[str, object]:
    out = tm(estate, "wave", "discover", "--session", "s")
    parsed: dict[str, object] = json.loads(out.splitlines()[0])
    return parsed


def decisions(estate: Path) -> list[dict[str, object]]:
    listed: list[dict[str, object]] = json.loads(tm(estate, "decision", "list", "--json"))
    return listed


def test_a_knot_raises_one_decision_naming_its_waiter_and_a_second_discovery_raises_nothing(
    knot: Path,
) -> None:
    payload = discover(knot)
    h = next(iter(payload["cycles"]))  # type: ignore[call-overload]

    discover(knot)

    raised = decisions(knot)
    assert [d["id"] for d in raised] == [f"decision-wait-cycle-{h}-1"]
    shown = json.loads(tm(knot, "decision", "get", raised[0]["id"], "--json"))  # type: ignore[arg-type]
    assert shown["title"].startswith("A2 is held in a wait cycle: A2 <- ")
    assert shown["title"].endswith(". Defer it?")
    assert [o["key"] for o in shown["decision"]["options"]] == ["defer", "wait"]
    assert shown["decision"]["options"][0]["label"] == "Defer A2"
    assert (
        shown["decision"]["options"][0]["description"]
        == "it leaves A's count; reopen it once B lands"
    )
    assert shown["decision"]["raised_by"] == shown["decision"]["subject"] == "A2"
    assert shown["blocked_tasks"] == ["A2"]


def test_the_lowest_priority_file_waiter_is_the_one_proposed(knot: Path) -> None:
    tm(knot, "task", "update", "B1", "--priority", "10")

    discover(knot)

    shown = json.loads(tm(knot, "decision", "get", decisions(knot)[0]["id"], "--json"))  # type: ignore[arg-type]
    assert shown["decision"]["subject"] == "B1"


def test_answering_defer_defers_the_waiter_and_the_next_discovery_finds_no_knot(
    knot: Path,
) -> None:
    discover(knot)
    decision = str(decisions(knot)[0]["id"])

    tm(knot, "decision", "answer", decision, "--option", "defer")

    assert discover(knot)["cycles"] == {}
    assert json.loads(tm(knot, "task", "get", "A2", "--json"))["status"] == "DEFERRED"
    assert [d["id"] for d in decisions(knot) if d["status"] == "OPEN"] == []


def test_a_knot_that_forms_again_after_a_deferral_raises_the_next_number(knot: Path) -> None:
    discover(knot)
    first = str(decisions(knot)[0]["id"])
    tm(knot, "decision", "answer", first, "--option", "defer")
    discover(knot)

    tm(knot, "task", "reopen", "A2", "--note", "the cycle may clear")
    discover(knot)

    assert sorted(str(d["id"]) for d in decisions(knot)) == [first, first.removesuffix("1") + "2"]


def test_a_knot_that_forms_again_after_a_withdrawal_raises_the_next_number(knot: Path) -> None:
    discover(knot)
    first = str(decisions(knot)[0]["id"])
    tm(knot, "decision", "withdraw", first)

    discover(knot)

    assert sorted(str(d["id"]) for d in decisions(knot)) == [first, first.removesuffix("1") + "2"]


@pytest.mark.parametrize("answer", [["--option", "wait"], ["--custom", "both land alone"]])
def test_a_knot_answered_wait_or_with_text_raises_nothing_more(
    knot: Path, answer: list[str]
) -> None:
    discover(knot)
    tm(knot, "decision", "answer", str(decisions(knot)[0]["id"]), *answer)

    discover(knot)

    assert len(decisions(knot)) == 1


def test_a_decision_is_withdrawn_once_its_knot_is_gone(knot: Path) -> None:
    discover(knot)
    first = str(decisions(knot)[0]["id"])

    tm(knot, "task", "update", "A2", "--set", 'declared_files=["h"]')
    assert discover(knot)["cycles"] == {}

    assert [(d["id"], d["status"]) for d in decisions(knot)] == [(first, "WITHDRAWN")]


def test_a_refused_raise_is_logged_and_tried_again_by_the_next_discovery(
    knot: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    real = Operations.add_decision
    refuse = [True]

    def add(self: Operations, *args: object, **kwargs: object) -> str:
        if refuse[0]:
            raise OperationError("refused", 409)
        return real(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Operations, "add_decision", add)

    payload = discover(knot)
    assert payload["cycles"] and decisions(knot) == []
    assert "not escalated: refused" in caplog.text

    refuse[0] = False
    discover(knot)

    assert len(decisions(knot)) == 1


def test_a_knot_with_no_file_wait_raises_nothing(
    knot: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("taskmanager.engine.discovery.file_holders", lambda *_: [])

    assert discover(knot)["cycles"]
    assert decisions(knot) == []


def test_a_refused_withdrawal_is_logged_and_the_discovery_still_answers(
    knot: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    discover(knot)
    tm(knot, "task", "update", "A2", "--set", 'declared_files=["h"]')

    def refuse(self: Operations, *args: object, **kwargs: object) -> None:
        raise OperationError("refused", 409)

    monkeypatch.setattr(Operations, "withdraw_decision", refuse)

    assert discover(knot)["cycles"] == {}
    assert "not withdrawn: refused" in caplog.text
    assert [d["status"] for d in decisions(knot)] == ["OPEN"]
