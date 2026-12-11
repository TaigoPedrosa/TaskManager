"""Two specs whose started tasks each hold a file the other spec's waiter declares both land: the
knot a write outside discovery forms is named by one decision, deferring its proposed task frees
both specs, and the deferred task is reopened and lands after."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Status
from taskmanager.engine.claims import Claims

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    add,
    attach_landing,
    commit,
    gated,
    git,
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
    """A1 and B1 declare f, A2 declares h until the knot is written, B2 declares g."""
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
    return claims


def _written(claims: Claims, landing: Any, node_id: str, path: str) -> None:
    started = claims.start(node_id, "implementer", "s1")
    while started.action == Action.BLOCKED and started.job is not None:
        assert landing.run(started.job) == JobState.SUCCEEDED
        started = claims.start(node_id, "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    _finish(claims, node_id, Path(started.worktree), path)


def _finish(claims: Claims, node_id: str, worktree: Path, path: str) -> None:
    commit(worktree, path, f"{node_id}\n", f"{node_id}: {path}")
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.IMPLEMENTED


def _landed(claims: Claims, landing: Any, node_id: str) -> None:
    claim = claims.start(node_id, "lander", "s1")
    while claim.action == Action.BLOCKED and claim.job is not None:
        assert landing.run(claim.job) == JobState.SUCCEEDED
        claim = claims.start(node_id, "lander", "s1")
    assert claim.action == Action.MERGE and claim.job is not None, claim.reason
    assert landing.run(claim.job) == JobState.SUCCEEDED


def test_the_incident_lands_both_specs_with_one_deferral_through_the_cycle_decision(
    tmp_path: Path,
) -> None:
    claims = _estate(tmp_path)
    landing = attach_landing(claims)
    worktrees: dict[str, Path] = {}
    for holder in ("A1", "B2"):
        started = claims.start(holder, "implementer", "s1")
        assert started.action == Action.IMPLEMENT and started.worktree, started.reason
        worktrees[holder] = Path(started.worktree)
    assert _discover(claims)["cycles"] == {}

    _tm(claims, "task", "update", "A2", "--set", 'declared_files=["g"]')
    payload = _discover(claims)

    assert len(payload["cycles"]) == 1
    knot = next(iter(payload["cycles"]))
    assert sorted(next(iter(payload["cycles"].values()))) == ["A", "A2", "B", "B1"]
    assert any(f"wait cycle {knot}" in line for line in payload["held"])
    raised = _decisions(claims)
    assert [d["id"] for d in raised] == [f"decision-wait-cycle-{knot}-1"]
    shown = json.loads(_tm(claims, "decision", "get", raised[0]["id"], "--json"))
    assert shown["decision"]["subject"] == "A2"
    assert len(_decisions(claims)) == 1

    _tm(claims, "decision", "answer", raised[0]["id"], "--option", "defer")

    assert _status(claims, "A2") == "DEFERRED"
    assert _discover(claims)["cycles"] == {}

    _finish(claims, "A1", worktrees["A1"], "f")
    _finish(claims, "B2", worktrees["B2"], "g")
    _landed(claims, landing, "A1")
    _landed(claims, landing, "A")
    git(claims.root / "api", "show", "origin/main:f")
    _landed(claims, landing, "B2")
    _written(claims, landing, "B1", "f")
    _landed(claims, landing, "B1")
    _landed(claims, landing, "B")
    assert [_status(claims, spec) for spec in ("A", "B")] == ["COMPLETED", "COMPLETED"]

    _tm(claims, "task", "reopen", "A", "--note", "the cycle is gone")
    _tm(claims, "task", "reopen", "A2", "--note", "the cycle is gone")
    _written(claims, landing, "A2", "g")
    _landed(claims, landing, "A2")
    _landed(claims, landing, "A")

    assert git(claims.root / "api", "show", "origin/main:g").strip() == "A2"
