"""A task whose hold on a file closes a wait cycle is released: discovery offers the waiter with a
line naming the hold, `tm task start` ledgers it, and the web draws it in Blocked and Events."""

import gc
import importlib.util
import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from taskmanager.cli.main import app

SCRIPT = Path(__file__).parents[1] / "web" / "seed_estate.py"
HOLDER, WAITER = "S1-P1-first", "S1-P1-second"
CYCLE = f"{WAITER} -> {HOLDER} -> {WAITER}"
RELEASED = f"hold on {HOLDER} (core:report.py) released: wait cycle {CYCLE}"

runner = CliRunner()


@dataclass
class Run:
    payload: dict[str, Any]
    before: dict[str, Any]
    started: dict[str, Any]
    after: dict[str, Any]
    unbroken: dict[str, Any]


def _tm(root: Path, *args: str) -> str:
    result = runner.invoke(app, [*args, "-C", str(root)])
    assert result.exit_code == 0, result.output
    return result.stdout


@pytest.fixture(scope="module")
def run(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Run]:
    spec = importlib.util.spec_from_file_location("seed_estate", SCRIPT)
    assert spec and spec.loader
    seed_estate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_estate)
    root = tmp_path_factory.mktemp("released")
    seed_estate.seed(root, "released")
    payload = json.loads(_tm(root, "wave", "discover", "--session", "s").splitlines()[0])
    before = seed_estate.document(root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("taskmanager.web.estate.released_waits", lambda _: {})
        unbroken = seed_estate.document(root)
    started = yaml.safe_load(
        _tm(root, "task", "start", WAITER, "--agent", "a", "--session", "s", "--yaml")
    )
    yield Run(payload, before, started, seed_estate.document(root), unbroken)
    gc.collect()


def test_discovery_offers_the_waiter_with_the_line_naming_the_released_hold(run: Run) -> None:
    offered = {entry["id"]: entry for entry in run.payload["chosen"]}

    assert offered[WAITER]["released"] == RELEASED
    assert not any(line.startswith(f"{WAITER}:") for line in run.payload["held"])


def test_the_estate_draws_the_released_hold_with_its_cycle_in_blocked(run: Run) -> None:
    assert run.before["estate"]["nodes"][WAITER]["blocked_by"] == [[HOLDER, "released", RELEASED]]


def test_the_waiter_is_scheduled_ahead_of_the_holder_it_started_past(run: Run) -> None:
    nodes = run.before["estate"]["nodes"]
    waiter = {step: wave for wave, step, _ in nodes[WAITER]["sched"]}
    holder = {step: wave for wave, step, _ in nodes[HOLDER]["sched"]}

    assert waiter["implement"] is not None and holder["fix"] is not None
    assert waiter["merge"] < holder["fix"]


def test_a_knot_with_no_released_hold_is_stuck_in_the_schedule(run: Run) -> None:
    nodes = run.unbroken["estate"]["nodes"]

    for node in (HOLDER, WAITER):
        assert [wave for wave, _, state in nodes[node]["sched"] if state == "planned"] == []
        assert any(state == "stuck" for _, _, state in nodes[node]["sched"])


def test_the_claim_goes_through(run: Run) -> None:
    assert run.started["action"] == "implement"


def test_task_start_ledgers_the_released_hold_and_events_word_it(run: Run) -> None:
    start = next(
        e for e in run.after["events"]["events"] if e["cmd"] == "task start" and e["node"] == WAITER
    )

    assert json.loads(start["raw"])["payload"]["released_holds"] == [
        {"holder": HOLDER, "key": "core:report.py", "cycle": [WAITER, HOLDER, WAITER]}
    ]
    assert start["body"] == [
        "Claimed by `a` on sonnet.",
        f"Started past {HOLDER}'s hold to break wait cycle {CYCLE}.",
    ]
