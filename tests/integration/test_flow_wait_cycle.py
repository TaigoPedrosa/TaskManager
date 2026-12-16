"""A plan whose implemented task holds a file its other task declares, and then depends on that
task, forms a knot discovery breaks by releasing the hold: the waiter starts, and no decision is
raised."""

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
from lifecycle_estate import (
    add,
    commit,
    gated,
    make_estate,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()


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


def _status(claims: Claims, node_id: str) -> str:
    return str(json.loads(_tm(claims, "task", "get", node_id, "--json"))["status"])


def _estate(tmp_path: Path) -> Claims:
    """A1 and B1 under plan P of spec S both declare f."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC, review=False, fix=False)
    add(claims, "P", NodeKind.PLAN, parent="S", merge=Merge.SPEC, review=False, fix=False)
    for node, priority in (("A1", 50), ("B1", 2)):
        add(
            claims,
            node,
            parent="P",
            merge=Merge.PARENT,
            review=False,
            fix=False,
            files=["f"],
            priority=priority,
        )
    return claims


def _finish(claims: Claims, node_id: str, worktree: Path, path: str) -> None:
    commit(worktree, path, f"{node_id}\n", f"{node_id}: {path}")
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.IMPLEMENTED


def test_the_incident_starts_its_waiter_past_the_released_hold_with_no_decision(
    tmp_path: Path,
) -> None:
    claims = _estate(tmp_path)
    started = claims.start("A1", "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree, started.reason
    _finish(claims, "A1", Path(started.worktree), "f")
    assert _discover(claims)["cycles"] == {}

    _tm(claims, "task", "depends", "A1", "--add", "B1")
    payload = _discover(claims)

    assert len(payload["cycles"]) == 1
    assert sorted(next(iter(payload["cycles"].values()))) == ["A1", "B1"]
    assert [entry["id"] for entry in payload["chosen"]] == ["B1"]
    assert "released: wait cycle B1 -> A1 -> B1" in payload["chosen"][0]["released"]
    assert _decisions(claims) == []

    waiter = claims.start("B1", "implementer", "s1")

    assert waiter.action == Action.IMPLEMENT, waiter.reason
    assert _status(claims, "B1") == "IMPLEMENTING"
