from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> None:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output


def build(root: Path) -> None:
    tm(root, "spec", "add", "S", "--slug", "S1")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tm(root, "task", "add", "T", "--plan", "S1-P1", "--slug", "T1")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("web-decision-spec", build, tmp_path / "estate")


def decisions(root: Path) -> dict[str, dict[str, Any]]:
    with TestClient(create_app(root)) as client:
        body = client.get("/api/estate").json()
    return {d["id"]: d for d in body["decisions"]}


def raise_decision(root: Path, slug: str, *extra: str) -> None:
    tm(
        root,
        "decision",
        "add",
        "Which way?",
        "--slug",
        slug,
        "--option",
        "a|Do X",
        "--option",
        "b|Do Y",
        "--recommend",
        "a",
        *extra,
    )


def test_a_decision_a_session_raised_is_filed_under_the_spec_of_the_node_it_blocks(
    root: Path,
) -> None:
    raise_decision(root, "way", "--raised-by", "session-1", "--blocks", "S1-P1-T1")

    found = decisions(root)["decision-way"]

    assert found["spec"] == "S1"
    assert found["holds"] == ["S1-P1-T1"]


def test_a_decision_with_no_blocked_node_and_a_session_is_filed_under_no_spec(root: Path) -> None:
    raise_decision(root, "free", "--raised-by", "session-1")

    assert decisions(root)["decision-free"]["spec"] is None


def test_a_decision_with_no_blocked_node_and_no_session_is_filed_under_no_spec(root: Path) -> None:
    raise_decision(root, "plain")

    assert decisions(root)["decision-plain"]["spec"] is None
