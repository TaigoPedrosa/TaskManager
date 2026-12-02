from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.di.container import create_container
from taskmanager.engine.operations import Operations

runner = CliRunner()
TASK = "S-P-t"
KEYS = ["merge", "notes", "reopen", "context", "body", "acceptance", "objective"]


def tm(*args: str) -> str:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output
    return res.output


@pytest.fixture
def root(tmp_path: Path) -> Path:
    tm("init", "-C", str(tmp_path))
    ops = create_container(tmp_path).get(Operations)
    ops.add_task("t", ops.add_plan("plan", ops.add_spec("spec", slug="S"), slug="P"), slug="t")
    for key in KEYS:
        body = "\n".join(f"{key} line {i}" for i in range(120)) if key == "merge" else f"{key} text"
        tm("section", "set", f"{TASK}:{key}", body, "-C", str(tmp_path))
    return tmp_path


def test_the_subagent_brief_leads_with_the_authored_sections_and_leaves_out_the_landing_log(
    root: Path,
) -> None:
    out = tm("render", TASK, "--view", "subagent", "-C", str(root))
    heads = [out.index(f"## {k.title()}") for k in ("objective", "acceptance", "body", "context")]
    assert heads == sorted(heads)
    assert out.index("notes text") > heads[-1]
    assert out.index("reopen text") > out.index("notes text")
    assert "merge line" not in out


def test_the_full_view_keeps_the_landing_log(root: Path) -> None:
    out = tm("render", TASK, "--view", "full", "-C", str(root))
    assert "merge line 0" in out
    assert out.index("merge line 0") < out.index("acceptance text")


def test_the_fix_guide_sends_a_fixer_to_the_landing_log() -> None:
    assert "tm section get <node-id>:merge" in tm("guide", "fix")
