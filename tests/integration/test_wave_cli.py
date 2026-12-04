import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app
from taskmanager.engine.discovery import djb2

runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def claimable(root: Path, count: int, *, strong: bool = False) -> None:
    """`count` claimable tasks in the repository `core`, each declaring a file of its own; with
    `strong`, each routes to the strong tier."""
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for n in range(count):
        ok(root, "task", "add", f"t{n}", "--plan", "S1-P1", "--slug", f"t{n}", "--repo", "core")
        task = f"S1-P1-t{n}"
        ok(root, "task", "update", task, "--set", f'declared_files=["f{n}.py"]')
        if strong:
            ok(root, "task", "update", task, "--models", "strong")


def three(root: Path) -> None:
    claimable(root, 3)


def two_strong(root: Path) -> None:
    claimable(root, 2, strong=True)


def one(root: Path) -> None:
    claimable(root, 1)


@pytest.fixture
def one_root(tmp_path: Path) -> Path:
    return copied("wave-cli-one", one, tmp_path / "estate")


@pytest.fixture
def three_root(tmp_path: Path) -> Path:
    return copied("wave-cli-three", three, tmp_path / "estate")


@pytest.fixture
def strong_root(tmp_path: Path) -> Path:
    return copied("wave-cli-strong", two_strong, tmp_path / "estate")


def batch(root: Path, session: str = "sess") -> dict[str, Any]:
    res = ok(root, "wave", "discover", "--session", session)
    data: dict[str, Any] = json.loads(res.stdout.splitlines()[0])
    return data


def test_wave_discover_prints_payload_then_a_matching_check_line_and_the_batch_as_lines(
    one_root: Path,
) -> None:
    root = one_root
    args = ["wave", "discover", "--spec", "S1", "--session", "sess-1"]

    res = tm(root, *args)

    assert res.exit_code == 0, res.stdout
    lines = res.stdout.rstrip("\n").split("\n")
    assert len(lines) == 2
    payload, check = lines
    n_str, h_str = check.removeprefix("__CHECK n=").split(" h=")
    data = json.loads(payload)
    assert [c["id"] for c in data["chosen"]] == ["S1-P1-t0"]
    assert int(n_str) == len(data["chosen"])
    assert int(h_str) == djb2(payload)

    plain = tm(root, *args, "--lines")

    assert plain.exit_code == 0, plain.stdout
    assert '"' not in plain.stdout and "{" not in plain.stdout
    chosen = data["chosen"][0]
    requires = ",".join(chosen["requires"]) or "-"
    assert plain.stdout.splitlines() == [
        f"N S1-P1-t0 {chosen['action']} {chosen['model']} {chosen['kind']} core {requires}",
        *[f"H {held}" for held in data["held"]],
        f"W {data['waiting_for_slot']}",
    ]

    cond = tm(
        root,
        *("task", "condition", "add", "S1-P1-t0", "--needs", "staging is up\nand seeded"),
        *("--command", "false"),
    )
    assert cond.exit_code == 0, cond.output
    held = tm(root, *args, "--lines")
    assert held.stdout.splitlines() == [
        "H S1-P1-t0: condition unmet: staging is up and seeded",
        "W 0",
    ]


def test_discover_chooses_at_most_dispatch_slots_nodes_and_counts_the_steps_other_sessions_run(
    three_root: Path,
) -> None:
    root = three_root
    ok(root, "config", "set", "dispatch.wave_size", "1")
    ok(root, "config", "set", "dispatch.slots", "2")

    data = batch(root)

    assert (len(data["chosen"]), data["waiting_for_slot"]) == (2, 1)

    ok(root, "task", "start", "S1-P1-t0", "--agent", "a0", "--session", "other")
    data = batch(root, "sess")

    assert len(data["chosen"]) == 1
    assert "S1-P1-t0" not in [c["id"] for c in data["chosen"]]


def test_dispatch_max_strong_holds_the_second_strong_node(strong_root: Path) -> None:
    root = strong_root
    ok(root, "config", "set", "dispatch.max_strong", "1")

    data = batch(root)

    assert len(data["chosen"]) == 1
    other = next(t for t in ("S1-P1-t0", "S1-P1-t1") if t != data["chosen"][0]["id"])
    assert data["held"] == [f"{other}: no free strong-model slot"]


def test_the_width_defaults_to_10_slots_and_5_strong(estate: Path) -> None:
    out = ok(estate, "config", "list").output

    assert "dispatch.slots = 10  (default)" in out
    assert "dispatch.max_strong = 5  (default)" in out


@pytest.mark.parametrize(("key", "value"), [("dispatch.slots", "0"), ("dispatch.max_strong", "x")])
def test_a_width_that_is_not_a_positive_int_is_refused_and_writes_nothing(
    estate: Path, key: str, value: str
) -> None:
    config = estate / ".taskmanager" / "config.yaml"
    before = config.read_bytes()

    res = tm(estate, "config", "set", key, value)

    assert res.exit_code == 1
    assert len(res.output.strip().splitlines()) == 1
    assert res.output.startswith(f"{key}: ")
    assert config.read_bytes() == before


def test_a_retired_width_flag_exits_2_naming_the_config_command(one_root: Path) -> None:
    root = one_root
    for flag, value, key in (
        ("--slots", "3", "dispatch.slots"),
        ("--max-strong", "1", "dispatch.max_strong"),
    ):
        res = tm(root, "wave", "discover", "--session", "sess", "--reserve", "r1", flag, value)

        assert res.exit_code == 2
        assert res.stderr.splitlines()[0] == (
            f"{flag} is no longer read: run tm config set {key} {value}"
        )
    with closing(sqlite3.connect(root / ".taskmanager" / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)


def test_wave_discover_help_lists_no_width_flag() -> None:
    res = runner.invoke(app, ["wave", "discover", "--help"])

    assert res.exit_code == 0
    assert "--session" in res.output
    assert "--slots" not in res.output and "--max-strong" not in res.output
