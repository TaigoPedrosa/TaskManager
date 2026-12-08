import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from taskmanager.cli.commands import task_release
from taskmanager.cli.main import app
from taskmanager.core.status import Status

runner = CliRunner()
URL = "http://desktop:6701"


@pytest.fixture(name="root")
def root_fixture(fresh_estate: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("TM_SESSION", raising=False)
    return fresh_estate


def invoke(root: Path, *args: str) -> tuple[str, str]:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert res.exit_code == 0, res.output
    return res.stdout, res.stderr


def serve(root: Path) -> None:
    record = {"pid": os.getpid(), "url": URL}
    (root / ".taskmanager" / "web.json").write_text(json.dumps(record), encoding="utf-8")


def decision_ids(root: Path) -> list[str]:
    return [d["id"] for d in json.loads(invoke(root, "decision", "list", "--json")[0])]


def test_an_added_decision_prints_its_id_on_stdout_and_how_to_answer_on_stderr(
    root: Path,
) -> None:
    out, err = invoke(root, "decision", "add", "Which?", "--raised-by", "S1")

    [decision_id] = decision_ids(root)
    assert decision_id in out
    assert "tm monitor" not in out
    assert "tm monitor --session S1" in err
    assert f"tm decision answer {decision_id} --option <key>" in err


def test_the_board_is_printed_only_while_tm_web_runs_for_the_estate(root: Path) -> None:
    assert "board:" not in invoke(root, "decision", "add", "One?")[1]

    serve(root)

    assert f"board: {URL}" in invoke(root, "decision", "add", "Two?")[1]


def test_without_raised_by_the_session_named_by_tm_session_raises_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TM_SESSION", "sess-9")

    err = invoke(root, "decision", "add", "Which?")[1]

    assert "tm monitor --session sess-9" in err
    [decision_id] = decision_ids(root)
    shown = json.loads(invoke(root, "decision", "get", decision_id, "--json")[0])
    assert shown["decision"]["raised_by"] == "sess-9"


def test_raised_by_wins_over_tm_session(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TM_SESSION", "sess-9")

    err = invoke(root, "decision", "add", "Which?", "--raised-by", "S1")[1]

    assert "tm monitor --session S1" in err
    assert "sess-9" not in err


def test_with_neither_no_monitor_line_is_printed(root: Path) -> None:
    err = invoke(root, "decision", "add", "Which?")[1]

    assert "tm monitor" not in err
    assert "tm decision answer" in err


class FakeClaims:
    def __init__(self, root: Path) -> None:
        self.root = root

    def release(self, node_id: str, **kwargs: object) -> Status:
        invoke(self.root, "decision", "add", "Waiting?", "--raised-by", node_id)
        return Status.READY


def test_a_blocked_release_that_raises_a_decision_prints_the_same_hints(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_release, "_claims", lambda r, agent: FakeClaims(root))
    serve(root)

    err = invoke(root, "task", "release", "X", "--blocked", "--decision", "Waiting?")[1]

    [decision_id] = decision_ids(root)
    assert "tm monitor --session X" in err
    assert f"tm decision answer {decision_id} --option <key>" in err
    assert f"board: {URL}" in err


class Quiet:
    def release(self, node_id: str, **kwargs: object) -> Status:
        return Status.READY


def test_a_blocked_release_without_a_decision_prints_no_hints(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_release, "_claims", lambda r, agent: Quiet())

    err = invoke(root, "task", "release", "X", "--blocked", "--depends", "Y")[1]

    assert err == ""


def test_a_release_whose_decision_was_not_found_prints_nothing(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_release, "_claims", lambda r, agent: Quiet())

    err = invoke(root, "task", "release", "X", "--blocked", "--decision", "Waiting?")[1]

    assert err == ""
