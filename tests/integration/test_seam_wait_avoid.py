"""A start that would close a wait cycle is refused and held in every reader, alone or as the second
of two starts in one wave, and it is claimable again once the holder's spec has landed."""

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
CYCLE = "starting it closes a wait cycle: A2 <- B <- B1 <- A <- A2"


def _tm(claims: Claims, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(claims.root)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _discover(claims: Claims, slots: int = 2) -> dict[str, Any]:
    _tm(claims, "config", "set", "dispatch.wave_size", str(slots))
    _tm(claims, "config", "set", "dispatch.slots", str(slots))
    out = _tm(claims, "wave", "discover", "--session", "s")
    payload: dict[str, Any] = json.loads(out.splitlines()[0])
    return payload


def _specs(tmp_path: Path, a1_started: bool) -> Claims:
    """Specs A and B on one target: A1 and B1 declare f, A2 and B2 declare g;
    A2 and B1 rank below A1 and B2, so a wave of two reaches A1 and B2 first."""
    claims = make_estate(tmp_path, config=gated("api"))
    for spec in ("A", "B"):
        add(claims, spec, NodeKind.SPEC, review=False, fix=False)
    add(claims, "A1", parent="A", merge=Merge.PARENT, review=False, fix=False, files=["f"])
    add(
        claims,
        "A2",
        parent="A",
        merge=Merge.PARENT,
        review=False,
        fix=False,
        files=["g"],
        priority=1,
    )
    add(
        claims,
        "B1",
        parent="B",
        merge=Merge.PARENT,
        review=False,
        fix=False,
        files=["f"],
        priority=1,
    )
    add(claims, "B2", parent="B", merge=Merge.PARENT, review=False, fix=False, files=["g"])
    if a1_started:
        started = claims.start("A1", "implementer", "s1")
        assert started.action == Action.IMPLEMENT, started.reason
    return claims


def test_a_start_that_would_close_a_cycle_is_refused_held_and_listed_as_a_blocker(
    tmp_path: Path,
) -> None:
    claims = _specs(tmp_path, a1_started=True)

    refused = claims.start("B2", "implementer", "s1")
    assert refused.action == Action.BLOCKED and refused.reason == CYCLE

    payload = _discover(claims)
    assert f"B2: {CYCLE}" in payload["held"]
    assert [entry["id"] for entry in payload["chosen"]] == ["A2"]

    blocked = json.loads(_tm(claims, "task", "get", "B2", "--json"))["blocked_by"]
    assert "A2" in json.dumps(blocked)


def _implemented(claims: Claims, node_id: str, path: str) -> None:
    started = claims.start(node_id, "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    commit(Path(started.worktree), path, f"{node_id}\n", f"{node_id}: {path}")
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.IMPLEMENTED


def _landed(claims: Claims, landing: Any, node_id: str) -> None:
    claim = claims.start(node_id, "lander", "s1")
    while claim.action == Action.BLOCKED and claim.job is not None:
        assert landing.run(claim.job) == JobState.SUCCEEDED
        claim = claims.start(node_id, "lander", "s1")
    assert claim.action == Action.MERGE and claim.job is not None, claim.reason
    assert landing.run(claim.job) == JobState.SUCCEEDED


def test_a_start_the_cycle_would_close_is_claimable_once_the_holders_spec_has_landed(
    tmp_path: Path,
) -> None:
    claims = _specs(tmp_path, a1_started=False)
    landing = attach_landing(claims)
    for task, path in (("A1", "f"), ("A2", "g")):
        _implemented(claims, task, path)
    for task in ("A1", "A2"):
        _landed(claims, landing, task)
    _landed(claims, landing, "A")
    git(claims.root / "api", "show", "origin/main:g")

    started = claims.start("B2", "implementer", "s1")

    assert started.action == Action.IMPLEMENT, started.reason


def test_two_starts_that_close_a_cycle_only_together_are_one_chosen_and_one_held(
    tmp_path: Path,
) -> None:
    claims = _specs(tmp_path, a1_started=False)

    payload = _discover(claims, slots=2)

    chosen = [entry["id"] for entry in payload["chosen"]]
    assert "A1" in chosen and "B2" not in chosen
    assert f"B2: {CYCLE}" in payload["held"]
