"""A knot written outside discovery is named by the held lines, the payload and `tm task get`,
raises one decision for the lower-priority waiter, and the decision is deferred, withdrawn when
the knot clears, raised anew when it re-forms, or left alone once answered `wait`."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, Merge
from taskmanager.engine.claims import Claims

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import add, gated, make_estate, unsynced  # noqa: F401

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()
MEMBERS = ["A", "A2", "B", "B1"]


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


def _declare(claims: Claims, node_id: str, path: str) -> None:
    _tm(claims, "task", "update", node_id, "--set", f'declared_files=["{path}"]')


def _estate(tmp_path: Path) -> Claims:
    """A1 and B1 declare f, A2 declares h until the knot is written, B2 declares g; A1 and B2
    have started; A2 and B1 rank below A1 and B2."""
    claims = make_estate(tmp_path, config=gated("api"))
    for spec in ("A", "B"):
        add(claims, spec, NodeKind.SPEC, review=False, fix=False)
    for node, parent, files, priority in (
        ("A1", "A", ["f"], 50),
        ("A2", "A", ["h"], 1),
        ("B1", "B", ["f"], 2),
        ("B2", "B", ["g"], 50),
    ):
        add(
            claims,
            node,
            parent=parent,
            merge=Merge.PARENT,
            review=False,
            fix=False,
            files=files,
            priority=priority,
        )
    for holder in ("A1", "B2"):
        started = claims.start(holder, "implementer", "s1")
        assert started.action == Action.IMPLEMENT, started.reason
    return claims


def _knotted(tmp_path: Path) -> tuple[Claims, str, dict[str, Any]]:
    claims = _estate(tmp_path)
    assert _discover(claims)["cycles"] == {}
    _declare(claims, "A2", "g")
    payload = _discover(claims)
    assert len(payload["cycles"]) == 1
    return claims, next(iter(payload["cycles"])), payload


def test_a_knot_written_outside_discovery_is_named_in_the_held_lines_the_payload_and_task_get(
    tmp_path: Path,
) -> None:
    claims, knot, payload = _knotted(tmp_path)

    assert payload["cycles"] == {knot: MEMBERS}
    for node in ("A2", "B1"):
        assert any(
            line.startswith(f"{node}:") and f"; wait cycle {knot}: " in line
            for line in payload["held"]
        ), payload["held"]
    lines = _tm(claims, "wave", "discover", "--session", "s", "--lines").splitlines()
    held = [line for line in lines if line.startswith("H ")]
    assert held and all(line.endswith(f"; wait cycle {knot}") for line in held), held
    for node in ("A2", "B1"):
        cycle = json.loads(_tm(claims, "task", "get", node, "--json"))["wait_cycle"]
        assert cycle and cycle[0] == cycle[-1] and set(cycle) == set(MEMBERS)
    assert json.loads(_tm(claims, "task", "get", "A1", "--json"))["wait_cycle"] is None


def test_the_knot_raises_one_decision_on_the_lower_priority_waiter_and_deferring_it_clears_the_knot(
    tmp_path: Path,
) -> None:
    claims, knot, _ = _knotted(tmp_path)

    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]
    shown = json.loads(_tm(claims, "decision", "get", _ids(claims)[0], "--json"))
    assert shown["decision"]["subject"] == "A2"
    _discover(claims)
    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]

    _tm(claims, "decision", "answer", _ids(claims)[0], "--option", "defer")

    assert _status(claims, "A2") == "DEFERRED"
    assert _discover(claims)["cycles"] == {}


def test_a_knot_that_clears_withdraws_its_decision_and_one_that_re_forms_raises_the_next(
    tmp_path: Path,
) -> None:
    claims, knot, _ = _knotted(tmp_path)
    first = f"decision-wait-cycle-{knot}-1"
    assert _ids(claims) == [first]

    _declare(claims, "A2", "h")
    assert _discover(claims)["cycles"] == {}

    shown = json.loads(_tm(claims, "decision", "get", first, "--json"))
    assert shown["status"] == "WITHDRAWN"

    _declare(claims, "A2", "g")
    payload = _discover(claims)

    assert list(payload["cycles"]) == [knot]
    assert _ids(claims) == [first, f"decision-wait-cycle-{knot}-2"]
    assert json.loads(_tm(claims, "decision", "get", _ids(claims)[1], "--json"))["status"] == "OPEN"


def test_answering_wait_raises_nothing_more_for_the_knot(tmp_path: Path) -> None:
    claims, knot, _ = _knotted(tmp_path)

    _tm(claims, "decision", "answer", _ids(claims)[0], "--option", "wait")
    payload = _discover(claims)

    assert list(payload["cycles"]) == [knot]
    assert _ids(claims) == [f"decision-wait-cycle-{knot}-1"]
    assert _status(claims, "A2") != "DEFERRED"
