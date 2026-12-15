"""A knot written outside discovery is named by the held lines, the payload and `tm task get`, and
its file hold is released. A knot discovery cannot break raises one decision for the file waiter,
and the decision is deferred, withdrawn when the knot clears, raised anew when it re-forms, or left
alone once answered `wait`."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, Merge, Status
from taskmanager.engine.claims import Claims

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import add, commit, gated, make_estate, unsynced  # noqa: F401
from support.owned import proved, tok

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()
MEMBERS = ["A1", "B1"]


def _tm(claims: Claims, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(claims.root)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _discover(claims: Claims) -> dict[str, Any]:
    payload: dict[str, Any] = json.loads(
        _tm(claims, "wave", "discover", "--session", "s").splitlines()[0]
    )
    return payload


def _decisions(claims: Claims) -> list[dict[str, Any]]:
    listed: list[dict[str, Any]] = json.loads(_tm(claims, "decision", "list", "--json"))
    return listed


def _ids(claims: Claims) -> list[str]:
    return [d["id"] for d in _decisions(claims)]


def _status(claims: Claims, node_id: str) -> str:
    return str(json.loads(_tm(claims, "task", "get", node_id, "--json"))["status"])


def _depend(claims: Claims, node_id: str, *, on: str, remove: bool = False) -> None:
    _tm(claims, "task", "depends", node_id, "--remove" if remove else "--add", on)


def _estate(tmp_path: Path) -> Claims:
    """A1 and B1 under plan P declare f; A1 has implemented and waits to land, B1 waits on it."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC, review=False, fix=False)
    add(claims, "P", NodeKind.PLAN, parent="S", merge=Merge.SPEC, review=False, fix=False)
    for node, files, priority in (("A1", ["f"], 50), ("B1", ["f"], 2)):
        add(
            claims,
            node,
            parent="P",
            merge=Merge.PARENT,
            review=False,
            fix=False,
            files=files,
            priority=priority,
        )
    started = claims.start("A1", "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    commit(Path(started.worktree), "f", "A1\n", "A1: f")
    proved(claims, "A1")
    assert claims.complete("A1", token=tok(claims, "A1")) == Status.IMPLEMENTED
    return claims


@pytest.fixture
def unbroken(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery sees no hold to release: the CLI keeps edges acyclic, so a knot with no hold edge
    can only be written by hand."""
    monkeypatch.setattr("taskmanager.engine.discovery.released_waits", lambda _: {})


def _knotted(tmp_path: Path) -> tuple[Claims, str, dict[str, Any]]:
    claims = _estate(tmp_path)
    assert _discover(claims)["cycles"] == {}
    _depend(claims, "A1", on="B1")
    payload = _discover(claims)
    assert len(payload["cycles"]) == 1
    return claims, next(iter(payload["cycles"])), payload


def test_a_knot_written_outside_discovery_is_named_in_the_held_lines_the_payload_and_task_get(
    tmp_path: Path,
) -> None:
    claims, knot, payload = _knotted(tmp_path)

    assert payload["cycles"] == {knot: MEMBERS}
    assert not any(line.startswith("B1:") for line in payload["held"]), payload["held"]
    assert any(
        line.startswith("A1:") and f"; wait cycle {knot}: " in line for line in payload["held"]
    ), payload["held"]
    assert [e["id"] for e in payload["chosen"]] == ["B1"]
    assert (
        payload["chosen"][0]["released"] == "hold on A1 (api:f) released: wait cycle B1 -> A1 -> B1"
    )
    assert _ids(claims) == []
    lines = _tm(claims, "wave", "discover", "--session", "s", "--lines").splitlines()
    held = [line for line in lines if line.startswith("H ")]
    assert held and all(line.endswith(f"; wait cycle {knot}") for line in held), held
    for node in MEMBERS:
        cycle = json.loads(_tm(claims, "task", "get", node, "--json"))["wait_cycle"]
        assert cycle and cycle[0] == cycle[-1] and set(cycle) == set(MEMBERS)
    assert json.loads(_tm(claims, "task", "get", "P", "--json"))["wait_cycle"] is None


def test_the_knot_raises_one_decision_on_the_lower_priority_waiter_and_deferring_it_clears_the_knot(
    tmp_path: Path,
    unbroken: None,
) -> None:
    claims, knot, _ = _knotted(tmp_path)

    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]
    shown = json.loads(_tm(claims, "decision", "get", _ids(claims)[0], "--json"))
    assert shown["decision"]["subject"] == "B1"
    _discover(claims)
    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]

    _tm(claims, "decision", "answer", _ids(claims)[0], "--option", "defer")

    assert _status(claims, "B1") == "DEFERRED"
    assert _discover(claims)["cycles"] == {}


def test_a_knot_that_clears_withdraws_its_decision_and_one_that_re_forms_raises_the_next(
    tmp_path: Path,
    unbroken: None,
) -> None:
    claims, knot, _ = _knotted(tmp_path)
    first = f"decision-wait-cycle-{knot}-1"
    assert _ids(claims) == [first]

    _depend(claims, "A1", on="B1", remove=True)
    assert _discover(claims)["cycles"] == {}

    shown = json.loads(_tm(claims, "decision", "get", first, "--json"))
    assert shown["status"] == "WITHDRAWN"

    _depend(claims, "A1", on="B1")
    payload = _discover(claims)

    assert list(payload["cycles"]) == [knot]
    assert _ids(claims) == [first, f"decision-wait-cycle-{knot}-2"]
    assert json.loads(_tm(claims, "decision", "get", _ids(claims)[1], "--json"))["status"] == "OPEN"


def test_answering_wait_raises_nothing_more_for_the_knot(tmp_path: Path, unbroken: None) -> None:
    claims, knot, _ = _knotted(tmp_path)

    _tm(claims, "decision", "answer", _ids(claims)[0], "--option", "wait")
    payload = _discover(claims)

    assert list(payload["cycles"]) == [knot]
    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]
    assert _status(claims, "B1") != "DEFERRED"


def test_a_knot_with_no_ready_task_to_defer_raises_no_decision(
    tmp_path: Path, unbroken: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = _estate(tmp_path)
    _depend(claims, "A1", on="B1")
    monkeypatch.setattr("taskmanager.engine.discovery._proposed", lambda *_: None)

    payload = _discover(claims)

    assert len(payload["cycles"]) == 1
    assert _ids(claims) == []
