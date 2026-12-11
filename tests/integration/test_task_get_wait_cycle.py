"""`tm task get` names the wait cycle a node sits in, as ids in `--json` and `--yaml` and as one
line in the text form, and says nothing for a node outside a knot; export carries none of it."""

import json
import sys
from pathlib import Path

import pytest
import yaml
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
CYCLE = ["A2", "B", "B1", "A", "A2"]


def _tm(claims: Claims, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(claims.root)])
    assert result.exit_code == 0, result.output
    return result.stdout


def _knot(tmp_path: Path) -> Claims:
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
    _tm(claims, "task", "update", "A2", "--set", 'declared_files=["g"]')
    return claims


def test_task_get_carries_the_cycle_in_json_and_yaml_and_null_outside_a_knot(
    tmp_path: Path,
) -> None:
    claims = _knot(tmp_path)

    as_json = json.loads(_tm(claims, "task", "get", "A2", "--json"))
    as_yaml = yaml.safe_load(_tm(claims, "task", "get", "A2", "--yaml"))
    outside = json.loads(_tm(claims, "task", "get", "A1", "--json"))

    assert as_json["wait_cycle"] == CYCLE
    assert as_yaml["wait_cycle"] == CYCLE
    assert outside["wait_cycle"] is None


def test_task_get_text_prints_a_wait_cycle_line_only_inside_a_knot(tmp_path: Path) -> None:
    claims = _knot(tmp_path)

    inside = _tm(claims, "task", "get", "A2")
    outside = _tm(claims, "task", "get", "A1")

    assert "Wait cycle: A2 <- B <- B1 <- A <- A2" in inside
    assert "Wait cycle" not in outside


def test_export_of_an_estate_in_a_knot_holds_no_wait_cycle(tmp_path: Path) -> None:
    claims = _knot(tmp_path)
    out = tmp_path / "exported"

    _tm(claims, "export", str(out))

    written = [p for p in out.rglob("*") if p.is_file()]
    assert written
    assert not [p for p in written if "wait_cycle" in p.read_text(errors="ignore")]
