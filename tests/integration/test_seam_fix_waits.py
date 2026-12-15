"""A fix waits on a started task of its own plan that declares its file, through every reader, and
holds no started task that lands on another branch."""

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import Action, JobState, Merge, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.web.app import create_app

# The estate helpers sit beside the unit tests, with no __init__.py: importable only once their
# directory is on sys.path, which a run of this file alone does not otherwise do.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "unit"))
from lifecycle_estate import (
    add,
    attach_landing,
    branch_at,
    commit,
    declare,
    gated,
    git,
    make_estate,
    on_branch,
    unsynced,  # noqa: F401
)
from support.owned import proved, tok

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()
WAIT = "declared files wait on U to land"


def _tm(claims: Claims, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(claims.root)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _held(claims: Claims) -> list[str]:
    payload = json.loads(_tm(claims, "wave", "discover", "--session", "s").splitlines()[0])
    held: list[str] = payload["held"]
    return held


def _blocked_by(claims: Claims, node_id: str) -> list[Any]:
    return list(json.loads(_tm(claims, "task", "get", node_id, "--json"))["blocked_by"])


def _estate_blocked_by(claims: Claims, node_id: str) -> list[list[str]]:
    with TestClient(create_app(claims.root)) as client:
        doc = client.get("/api/estate").json()
    blocked: list[list[str]] = doc["nodes"][node_id]["blocked_by"]
    return blocked


def _implemented(claims: Claims, node_id: str, path: str) -> None:
    started = claims.start(node_id, "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    commit(Path(started.worktree), path, f"{node_id}\n", f"{node_id}: {path}")
    declare(claims, node_id, path)
    proved(claims, node_id)
    assert claims.complete(node_id, token=tok(claims, node_id)) == Status.IMPLEMENTED


def _rejected(claims: Claims, node_id: str, path: str) -> None:
    assert claims.start(node_id, "reviewer", "s1").action == Action.REVIEW
    claims.add_finding(node_id, Severity.BLOCKING, path, "breaks", token=tok(claims, node_id))
    assert (
        claims.review(node_id, approve=False, clean=False, token=tok(claims, node_id))
        == Status.REVIEWED
    )


def _reviewed_task_estate(tmp_path: Path) -> Claims:
    """T and U under plan PA of spec SA: T implemented and rejected, U started on an unrelated
    file and then declaring T's."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "SA", NodeKind.SPEC, review=False, fix=False)
    add(claims, "PA", NodeKind.PLAN, parent="SA", merge=Merge.PARENT)
    add(claims, "T", parent="PA", merge=Merge.PARENT, review=True, fix=True, files=["f.py"])
    add(claims, "U", parent="PA", merge=Merge.PARENT, review=False, fix=False, files=["h.py"])
    api = claims.root / "api"
    branch_at(api, "tm/SA")
    branch_at(api, "tm/PA")
    _implemented(claims, "T", "f.py")
    _rejected(claims, "T", "f.py")
    started = claims.start("U", "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    commit(Path(started.worktree), "u.py", "U\n", "U: u.py")
    declare(claims, "U", "f.py", "u.py")
    return claims


def test_a_rejected_tasks_fix_is_held_by_a_started_task_of_its_plan_in_every_reader(
    tmp_path: Path,
) -> None:
    claims = _reviewed_task_estate(tmp_path)

    refused = claims.start("T", "fixer", "s1")
    assert refused.action == Action.BLOCKED and refused.reason == WAIT
    assert f"T: {WAIT}" in _held(claims)
    assert _blocked_by(claims, "T") == ["U"]
    assert ["U", "overlap"] in _estate_blocked_by(claims, "T")


def test_a_rejected_tasks_fix_claim_after_the_holder_lands_on_the_plan_syncs_it_into_the_task_branch(
    tmp_path: Path,
) -> None:
    claims = _reviewed_task_estate(tmp_path)
    landing = attach_landing(claims)
    api = claims.root / "api"
    proved(claims, "U")
    assert claims.complete("U", token=tok(claims, "U")) == Status.IMPLEMENTED

    merge = claims.start("U", "lander", "s1")
    assert merge.action == Action.MERGE and merge.job is not None, merge.reason
    assert landing.run(merge.job) == JobState.SUCCEEDED
    assert git(api, "show", "tm/PA:u.py") == "U"

    syncing: list[str] = []
    claim = claims.start("T", "fixer", "s1")
    while claim.action == Action.BLOCKED:
        assert claim.job is not None, claim.reason
        syncing.append(claim.reason or "")
        assert landing.run(claim.job) == JobState.SUCCEEDED
        claim = claims.start("T", "fixer", "s1")

    assert syncing == ["syncing tm/T"]
    git(api, "merge-base", "--is-ancestor", "tm/PA", "tm/T")
    assert claim.action == Action.FIX
    assert (Path(claim.worktrees["api"]) / "u.py").read_text() == "U\n"


def test_two_rejected_tasks_of_different_specs_sharing_a_file_release_one_hold_in_discovery(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "SA", NodeKind.SPEC, review=False, fix=False)
    add(claims, "SB", NodeKind.SPEC, review=False, fix=False)
    add(claims, "T", parent="SA", merge=Merge.SPEC, review=True, fix=True, files=["f.py"])
    add(claims, "U", parent="SB", merge=Merge.SPEC, review=True, fix=True, files=["g.py"])
    _implemented(claims, "T", "f.py")
    _implemented(claims, "U", "g.py")
    _rejected(claims, "T", "f.py")
    _rejected(claims, "U", "g.py")
    declare(claims, "U", "f.py")

    payload = json.loads(_tm(claims, "wave", "discover", "--session", "s").splitlines()[0])

    assert not any(line.startswith("T:") for line in payload["held"])
    assert any(
        line.startswith("U: declared files wait on T to land; wait cycle ")
        for line in payload["held"]
    )
    offered = {entry["id"]: entry for entry in payload["chosen"]}
    assert offered["T"]["released"] == "hold on U (api:f.py) released: wait cycle T -> U -> T"


def test_a_landed_containers_fix_waits_on_no_started_task_landing_elsewhere(
    tmp_path: Path,
) -> None:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "SA", NodeKind.SPEC, review=True, fix=True, status=Status.IMPLEMENTED)
    add(claims, "T", parent="SA", merge=Merge.PARENT, status=Status.COMPLETED, files=["f.py"])
    add(claims, "SB", NodeKind.SPEC, review=False, fix=False)
    add(claims, "U", parent="SB", merge=Merge.SPEC, review=False, fix=False, files=["h.py"])
    api = claims.root / "api"
    on_branch(api, "tm/SA", "f.py", "T\n")
    landing = attach_landing(claims)
    land = claims.start("SA", "merger", "s1")
    assert land.action == Action.MERGE and land.job is not None, land.reason
    assert landing.run(land.job) == JobState.SUCCEEDED
    _rejected(claims, "SA", "f.py")
    started = claims.start("U", "implementer", "s1")
    assert started.action == Action.IMPLEMENT and started.worktree is not None, started.reason
    commit(Path(started.worktree), "u.py", "U\n", "U: u.py")
    declare(claims, "U", "f.py", "u.py")

    assert not any(line.startswith("SA: declared files wait") for line in _held(claims))
    assert _blocked_by(claims, "SA") == []
    assert ["U", "overlap"] not in _estate_blocked_by(claims, "SA")
    claim = claims.start("SA", "fixer", "s1")

    assert claim.action == Action.FIX
