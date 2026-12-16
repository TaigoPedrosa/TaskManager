import json
import subprocess
from pathlib import Path

import pytest
from support.closing import closed_with_test
from support.proofs import prove_estate
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.di.container import create_container
from taskmanager.engine.config import ConfigStore
from taskmanager.engine.operations import Operations

runner = CliRunner()


@pytest.fixture
def estate(tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    root.mkdir()
    assert runner.invoke(app, ["init", "-C", str(root)]).exit_code == 0
    subprocess.run(["git", "init", "-q", str(root / "api")], check=True)
    ConfigStore(root).set("repos.api.gates.main.command", "true")
    ConfigStore(root).set("repos.api.gates.main.failing_pattern", r"^(FAIL \S+)$")
    ConfigStore(root).set("dispatch.wave_size", "5")
    ConfigStore(root).set("dispatch.slots", "5")
    ops = closed_with_test(create_container(root)).get(Operations)
    spec = ops.add_spec("Limit", slug="L")
    plan = ops.add_plan("Limit", spec, slug="P", review=False, fix=False)
    for name in ("A", "B", "C"):
        task = ops.add_task(name, plan, slug=name)
        ops.update_node(task, repo="api")
    prove_estate(root)
    return root


def _chosen(root: Path, *args: str, run: str = "r") -> list[str]:
    res = runner.invoke(
        app, ["wave", "discover", "--session", "s", "--reserve", run, *args, "-C", str(root)]
    )
    assert res.exit_code == 0, res.output
    return [c["id"] for c in json.loads(res.output.splitlines()[0])["chosen"]]


def test_a_limit_below_the_free_width_reserves_only_that_many(estate: Path) -> None:
    assert len(_chosen(estate, "--reserve-limit", "2")) == 2
    assert len(_chosen(estate, run="other")) == 1


def test_no_limit_reserves_every_node_the_width_takes(estate: Path) -> None:
    assert len(_chosen(estate)) == 3


def test_a_limit_above_the_free_width_changes_nothing(estate: Path) -> None:
    assert len(_chosen(estate, "--reserve-limit", "9")) == 3


def test_a_limit_below_one_is_refused(estate: Path) -> None:
    res = runner.invoke(
        app, ["wave", "discover", "--session", "s", "--reserve-limit", "0", "-C", str(estate)]
    )
    assert res.exit_code != 0
