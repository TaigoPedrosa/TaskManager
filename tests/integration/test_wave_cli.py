import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.discovery import djb2

runner = CliRunner()


def gated_core(root: Path) -> None:
    """The repository `core`, cloned under the root with a main gate, so discovery offers it."""
    subprocess.run(["git", "init", "-q", str(root / "core")], check=True)
    gate = ["config", "set", "repos.core.gates.main.command", "true", "--path", str(root)]
    assert runner.invoke(app, gate).exit_code == 0


def test_wave_discover_prints_payload_then_a_matching_check_line(tmp_path: Path) -> None:
    runner.invoke(app, ["init", "--path", str(tmp_path)])
    runner.invoke(app, ["spec", "add", "Auth Spec", "--slug", "AUTH", "--path", str(tmp_path)])
    runner.invoke(
        app,
        ["plan", "add", "User Plan", "--spec", "AUTH", "--slug", "USER", "--path", str(tmp_path)],
    )
    runner.invoke(
        app,
        [
            "task",
            "add",
            "Add login",
            "--plan",
            "AUTH-USER",
            "--slug",
            "T1",
            "--path",
            str(tmp_path),
        ],
    )
    # Claimable as `implement` needs a target repository: that's what routes its worktree.
    gated_core(tmp_path)
    updated = runner.invoke(
        app, ["task", "update", "AUTH-USER-T1", "--repo", "core", "--path", str(tmp_path)]
    )
    assert updated.exit_code == 0, updated.output

    res = runner.invoke(
        app,
        [
            "wave",
            "discover",
            "--spec",
            "AUTH",
            "--session",
            "sess-1",
            "--path",
            str(tmp_path),
        ],
    )

    assert res.exit_code == 0, res.stdout
    lines = res.stdout.rstrip("\n").split("\n")
    assert len(lines) == 2
    payload, check = lines
    match = check.removeprefix("__CHECK n=")
    n_str, h_str = match.split(" h=")

    data = json.loads(payload)
    assert [c["id"] for c in data["chosen"]] == ["AUTH-USER-T1"]
    assert int(n_str) == len(data["chosen"])
    assert int(h_str) == djb2(payload)


def test_wave_discover_lines_prints_the_batch_without_json(tmp_path: Path) -> None:
    runner.invoke(app, ["init", "--path", str(tmp_path)])
    runner.invoke(app, ["spec", "add", "Auth Spec", "--slug", "AUTH", "--path", str(tmp_path)])
    runner.invoke(
        app,
        ["plan", "add", "User Plan", "--spec", "AUTH", "--slug", "USER", "--path", str(tmp_path)],
    )
    runner.invoke(
        app,
        [
            "task",
            "add",
            "Add login",
            "--plan",
            "AUTH-USER",
            "--slug",
            "T1",
            "--path",
            str(tmp_path),
        ],
    )
    gated_core(tmp_path)
    updated = runner.invoke(
        app, ["task", "update", "AUTH-USER-T1", "--repo", "core", "--path", str(tmp_path)]
    )
    assert updated.exit_code == 0, updated.output
    args = ["wave", "discover", "--spec", "AUTH", "--session", "sess-1", "--path", str(tmp_path)]

    as_json = json.loads(runner.invoke(app, args).stdout.split("\n")[0])
    res = runner.invoke(app, [*args, "--lines"])

    assert res.exit_code == 0, res.stdout
    assert '"' not in res.stdout and "{" not in res.stdout
    chosen = as_json["chosen"][0]
    requires = ",".join(chosen["requires"]) or "-"
    assert res.stdout.splitlines() == [
        f"N AUTH-USER-T1 {chosen['action']} {chosen['model']} {chosen['kind']} core {requires}",
        *[f"H {held}" for held in as_json["held"]],
        f"W {as_json['waiting_for_slot']}",
    ]


def test_wave_discover_lines_keeps_a_multiline_held_reason_on_one_line(tmp_path: Path) -> None:
    root = ["--path", str(tmp_path)]
    subprocess.run(["git", "init", "-q", str(tmp_path / "core")], check=True)
    for args in (
        ["init"],
        ["spec", "add", "Auth Spec", "--slug", "AUTH"],
        ["plan", "add", "User Plan", "--spec", "AUTH", "--slug", "USER"],
        ["task", "add", "Add login", "--plan", "AUTH-USER", "--slug", "T1"],
        ["task", "update", "AUTH-USER-T1", "--repo", "core"],
        ["task", "condition", "add", "AUTH-USER-T1", "--needs", "staging is up\nand seeded"]
        + ["--command", "false"],
    ):
        assert runner.invoke(app, [*args, *root]).exit_code == 0, args

    res = runner.invoke(
        app,
        ["wave", "discover", "--lines", "--spec", "AUTH", "--session", "sess-1", *root],
    )

    assert res.exit_code == 0, res.stdout
    assert res.stdout.splitlines() == [
        "H AUTH-USER-T1: condition unmet: staging is up and seeded",
        "W 0",
    ]


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def claimable(root: Path, count: int, *, strong: bool = False) -> list[str]:
    """`count` claimable tasks in the repository `core`, each declaring a file of its own; with
    `strong`, each routes to the strong tier."""
    git(root, "init", "--bare", "-b", "main", str(root / "core.git"))
    git(root, "clone", str(root / "core.git"), str(root / "core"))
    work = root / "core"
    git(work, "config", "user.email", "ci@example.com")
    git(work, "config", "user.name", "CI")
    git(work, "commit", "--allow-empty", "-m", "init")
    git(work, "push", "origin", "HEAD:main")
    git(work, "fetch", "origin")
    ok(root, "init")
    ok(root, "config", "set", "repos.core.gates.main.command", "true")
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    tasks = []
    for n in range(count):
        ok(root, "task", "add", f"t{n}", "--plan", "S1-P1", "--slug", f"t{n}", "--repo", "core")
        task = f"S1-P1-t{n}"
        ok(root, "task", "update", task, "--set", f'declared_files=["f{n}.py"]')
        if strong:
            ok(root, "task", "update", task, "--models", "strong")
        tasks.append(task)
    return tasks


def batch(root: Path, session: str = "sess") -> dict[str, Any]:
    res = ok(root, "wave", "discover", "--session", session)
    data: dict[str, Any] = json.loads(res.stdout.splitlines()[0])
    return data


def test_discover_chooses_at_most_dispatch_slots_nodes(tmp_path: Path) -> None:
    claimable(tmp_path, 3)
    ok(tmp_path, "config", "set", "dispatch.wave_size", "1")
    ok(tmp_path, "config", "set", "dispatch.slots", "2")

    data = batch(tmp_path)

    assert (len(data["chosen"]), data["waiting_for_slot"]) == (2, 1)


def test_a_step_another_session_runs_fills_a_slot_of_the_estate(tmp_path: Path) -> None:
    tasks = claimable(tmp_path, 3)
    ok(tmp_path, "config", "set", "dispatch.wave_size", "1")
    ok(tmp_path, "config", "set", "dispatch.slots", "2")
    ok(tmp_path, "task", "start", tasks[0], "--agent", "a0", "--session", "other")

    data = batch(tmp_path, "sess")

    assert len(data["chosen"]) == 1
    assert tasks[0] not in [c["id"] for c in data["chosen"]]


def test_dispatch_max_strong_holds_the_second_strong_node(tmp_path: Path) -> None:
    tasks = claimable(tmp_path, 2, strong=True)
    ok(tmp_path, "config", "set", "dispatch.max_strong", "1")

    data = batch(tmp_path)

    assert len(data["chosen"]) == 1
    other = next(t for t in tasks if t != data["chosen"][0]["id"])
    assert data["held"] == [f"{other}: no free strong-model slot"]


def test_the_width_defaults_to_10_slots_and_5_strong(tmp_path: Path) -> None:
    ok(tmp_path, "init")

    out = ok(tmp_path, "config", "list").output

    assert "dispatch.slots = 10  (default)" in out
    assert "dispatch.max_strong = 5  (default)" in out


@pytest.mark.parametrize(("key", "value"), [("dispatch.slots", "0"), ("dispatch.max_strong", "x")])
def test_a_width_that_is_not_a_positive_int_is_refused_and_writes_nothing(
    tmp_path: Path, key: str, value: str
) -> None:
    ok(tmp_path, "init")

    res = tm(tmp_path, "config", "set", key, value)

    assert res.exit_code == 1
    assert len(res.output.strip().splitlines()) == 1
    assert res.output.startswith(f"{key}: ")
    assert not (tmp_path / ".taskmanager" / "config.yaml").exists()


@pytest.mark.parametrize(
    ("flag", "value", "key"),
    [("--slots", "3", "dispatch.slots"), ("--max-strong", "1", "dispatch.max_strong")],
)
def test_a_retired_width_flag_exits_2_naming_the_config_command(
    tmp_path: Path, flag: str, value: str, key: str
) -> None:
    claimable(tmp_path, 1)

    res = tm(tmp_path, "wave", "discover", "--session", "sess", "--reserve", "r1", flag, value)

    assert res.exit_code == 2
    assert res.stderr.splitlines()[0] == (
        f"{flag} is no longer read: run tm config set {key} {value}"
    )
    with closing(sqlite3.connect(tmp_path / ".taskmanager" / "state.db")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)


def test_wave_discover_help_lists_no_width_flag(tmp_path: Path) -> None:
    res = runner.invoke(app, ["wave", "discover", "--help"])

    assert res.exit_code == 0
    assert "--session" in res.output
    assert "--slots" not in res.output and "--max-strong" not in res.output
