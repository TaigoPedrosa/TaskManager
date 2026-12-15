"""A claim's route through the real CLI: strong counting, the ledger row, the web body and the
harness profile."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.web.app import create_app

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def build(root: Path, *, strong: tuple[str, ...] = ()) -> None:
    """Tasks `S1-P1-a` and `S1-P1-b` in the repository `core`; those in `strong` route to the
    strong tier."""
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for slug in ("a", "b"):
        ok(root, "task", "add", slug, "--plan", "S1-P1", "--slug", slug)
        ok(root, "task", "update", f"S1-P1-{slug}", "--repo", "core")
        if slug in strong:
            ok(root, "task", "update", f"S1-P1-{slug}", "--models", "strong")


def build_strong(root: Path) -> None:
    build(root, strong=("a", "b"))


@pytest.fixture
def plain_root(tmp_path: Path) -> Path:
    return copied("routing-seams", build, tmp_path / "estate")


@pytest.fixture
def strong_root(tmp_path: Path) -> Path:
    return copied("routing-seams-strong", build_strong, tmp_path / "estate")


def discover(root: Path, session: str) -> list[str]:
    res = ok(
        root,
        *("wave", "discover", "--harness", "claude-code", "--lines"),
        *("--session", session),
    )
    return res.stdout.splitlines()


def claim(root: Path, *flags: str) -> dict[str, Any]:
    res = ok(root, "task", "start", "S1-P1-a", "--agent", "a1", "--session", "s1", *flags)
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return step


def test_a_strong_claim_keeps_counting_against_max_strong_in_a_later_discovery(
    strong_root: Path,
) -> None:
    tmp_path = strong_root
    ok(tmp_path, "config", "set", "dispatch.max_strong", "1")

    first = discover(tmp_path, "s1")

    chosen = [line for line in first if line.startswith("N ")]
    assert len(chosen) == 1 and chosen[0].split()[3] == "opus"
    held = [line for line in first if line.startswith("H ")]
    other = "S1-P1-b" if "S1-P1-a" in chosen[0] else "S1-P1-a"
    assert held == [f"H {other}: no free strong-model slot"]

    ok(tmp_path, "task", "start", chosen[0].split()[1], "--agent", "a1", "--session", "s1")
    second = discover(tmp_path, "s1")

    assert [line for line in second if line.startswith("N ")] == []
    assert f"H {other}: no free strong-model slot" in second


def test_a_claim_records_its_route_and_model_and_the_web_steps_show_them(plain_root: Path) -> None:
    tmp_path = plain_root

    step = claim(tmp_path, "--harness", "claude-code")

    assert (step["route"], step["model"]) == ("standard", "sonnet")
    with TestClient(create_app(tmp_path)) as client:
        steps = client.get("/api/nodes/S1-P1-a").json()["steps"]
    assert [(s["action"], s["route"], s["model"]) for s in steps] == [
        ("implement", "standard", "sonnet")
    ]
    with DatabaseManager(tmp_path / ".taskmanager") as db:
        events = LedgerRepository(db).events_of(["S1-P1-a"])["S1-P1-a"]
    [start] = [e for e in events if e.command == "task start"]
    assert steps[0]["start_id"] == f"h{start.id}"
    events = json.loads(ok(tmp_path, "task", "get", "S1-P1-a", "--json").stdout)
    assert events["lease"]["route"] == "standard"
    assert "model" not in events["lease"]

    ok(tmp_path, "task", "release", "S1-P1-a", "--agent", "a1", "--token", step["token"])
    bare = claim(tmp_path, "--harness", "codex")

    assert bare["model"] is None
    assert bare["model_note"] == "harness default: harnesses.codex.models.standard is unset"

    ok(tmp_path, "task", "release", "S1-P1-a", "--agent", "a1", "--token", bare["token"])
    ok(tmp_path, "config", "set", "harnesses.codex.models.standard", "gpt-6.1-sol")
    mapped = claim(tmp_path, "--harness", "codex")

    assert (mapped["model"], mapped["route"]) == ("gpt-6.1-sol", "standard")
    assert "model_note" not in mapped
