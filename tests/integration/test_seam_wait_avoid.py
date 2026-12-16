"""Tasks of two specs sharing files hold nothing, so every start is claimable and no wave holds one
behind another."""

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
from lifecycle_estate import (
    add,
    gated,
    make_estate,
    unsynced,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("unsynced")

runner = CliRunner()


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


def _specs(tmp_path: Path) -> Claims:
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
    return claims


def test_a_task_sharing_a_file_with_a_started_task_of_another_spec_is_claimable_and_listed_free(
    tmp_path: Path,
) -> None:
    claims = _specs(tmp_path)
    started = claims.start("A1", "implementer", "s1")
    assert started.action == Action.IMPLEMENT, started.reason

    claimed = claims.start("B1", "implementer", "s1")

    assert claimed.action == Action.IMPLEMENT, claimed.reason
    payload = _discover(claims)
    assert not any("wait" in line for line in payload["held"]), payload["held"]
    assert payload["cycles"] == {}


def test_a_wave_chooses_the_tasks_of_two_specs_sharing_files_together(tmp_path: Path) -> None:
    claims = _specs(tmp_path)

    payload = _discover(claims, slots=4)

    assert sorted(entry["id"] for entry in payload["chosen"]) == ["A1", "A2", "B1", "B2"]
