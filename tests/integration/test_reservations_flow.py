import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from support.clock import FakeClock
from support.owned import owned_args
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app

runner = CliRunner()
TASKS = ["S1-P1-a", "S1-P1-b", "S1-P1-c"]


def tm(root: Path, *args: str) -> Any:
    res = runner.invoke(app, [*owned_args(root, args), "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def build(tmp_path: Path) -> None:
    tm(tmp_path, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    tm(tmp_path, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for task in TASKS:
        tm(tmp_path, "task", "add", task, "--plan", "S1-P1", "--slug", task[-1])
        tm(tmp_path, "task", "update", task, "--repo", "core")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    return copied("reservations-flow", build, tmp_path / "estate")


def width(root: Path, slots: int) -> None:
    # wave_size first: it must never exceed slots.
    tm(root, "config", "set", "dispatch.wave_size", "1")
    tm(root, "config", "set", "dispatch.slots", str(slots))


def discover(root: Path, session: str, run: str) -> list[str]:
    out = tm(root, "wave", "discover", "--session", session, "--reserve", run).stdout
    chosen: list[dict[str, Any]] = json.loads(out.split("\n")[0])["chosen"]
    return [c["id"] for c in chosen]


def start(root: Path, node_id: str, session: str) -> None:
    tm(root, "task", "start", node_id, "--agent", f"agent-{node_id}", "--session", session)


def test_two_waves_of_one_session_and_another_session_choose_disjoint_nodes(root: Path) -> None:
    width(root, 2)
    first = discover(root, "S", "r1")
    width(root, 3)
    second = discover(root, "S", "r2")
    # Slots to spare, so only the reservations keep the other session off these nodes.
    width(root, 6)
    other = discover(root, "T", "r3")

    assert len(first) == 2
    assert len(second) == 1
    assert sorted(first + second) == TASKS
    assert other == []


def test_two_unclaimed_reservations_fill_both_slots_until_a_step_completes(root: Path) -> None:
    width(root, 2)
    held = discover(root, "S", "r1")
    assert len(held) == 2

    assert discover(root, "S", "r2") == []

    for node_id in held:
        start(root, node_id, "S")
    assert discover(root, "S", "r3") == []
    tm(root, "task", "complete", held[0], "--agent", f"agent-{held[0]}")

    freed = discover(root, "S", "r4")
    assert len(freed) == 1
    assert freed != [held[1]]


def test_a_reservation_is_ignored_once_600_seconds_pass_on_the_clock(
    root: Path, clock: FakeClock
) -> None:
    clock.into("taskmanager.engine.discovery")
    width(root, 3)
    assert sorted(discover(root, "S", "r1")) == TASKS
    width(root, 6)

    clock.advance(599)
    assert discover(root, "T", "r2") == []

    clock.advance(2)
    assert sorted(discover(root, "T", "r3")) == TASKS
