import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from integration.flow_estate import copied, quick_tm  # noqa: F401
from taskmanager.cli.main import app

runner = CliRunner()


def build(root: Path) -> None:
    for args in (
        ["spec", "add", "S", "--slug", "S1"],
        ["plan", "add", "P", "--spec", "S1", "--slug", "P1"],
        ["task", "add", "T", "--plan", "S1-P1", "--slug", "T1"],
    ):
        assert runner.invoke(app, [*args, "-C", str(root)]).exit_code == 0


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("decisions-cli", build, tmp_path / "estate")


def test_decision_add_blocks_task_and_reads_awaiting_decision(root: Path) -> None:
    res = runner.invoke(
        app,
        [
            "decision",
            "add",
            "Which way?",
            "--slug",
            "way",
            "--option",
            "a|Do X",
            "--option",
            "b|Do Y",
            "--recommend",
            "a",
            "--blocks",
            "S1-P1-T1",
            "-C",
            str(root),
        ],
    )
    assert res.exit_code == 0, res.output
    assert "decision-way" in res.output

    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "AWAITING_DECISION"
    assert task["awaiting_decisions"] == ["decision-way"]


def test_decision_list_filters_by_status(root: Path) -> None:
    runner.invoke(app, ["decision", "add", "Q1", "--slug", "q1", "-C", str(root)])
    runner.invoke(app, ["decision", "add", "Q2", "--slug", "q2", "-C", str(root)])
    runner.invoke(app, ["decision", "withdraw", "decision-q2", "-C", str(root)])

    open_out = runner.invoke(
        app, ["decision", "list", "--status", "open", "--json", "-C", str(root)]
    ).stdout
    assert "decision-q1" in open_out
    assert "decision-q2" not in open_out

    withdrawn_out = runner.invoke(
        app, ["decision", "list", "--status", "withdrawn", "--json", "-C", str(root)]
    ).stdout
    assert "decision-q2" in withdrawn_out


def test_decision_answer_reopen_and_unblocks_task(root: Path) -> None:
    runner.invoke(
        app,
        [
            "decision",
            "add",
            "Which way?",
            "--slug",
            "way",
            "--option",
            "a|Do X",
            "--blocks",
            "S1-P1-T1",
            "-C",
            str(root),
        ],
    )
    res = runner.invoke(
        app, ["decision", "answer", "decision-way", "--option", "a", "-C", str(root)]
    )
    assert res.exit_code == 0, res.output

    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "READY"

    res = runner.invoke(app, ["decision", "reopen", "decision-way", "-C", str(root)])
    assert res.exit_code == 0, res.output
    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "AWAITING_DECISION"


def test_decision_withdraw_unblocks_task(root: Path) -> None:
    runner.invoke(
        app,
        [
            "decision",
            "add",
            "Which way?",
            "--slug",
            "way",
            "--blocks",
            "S1-P1-T1",
            "-C",
            str(root),
        ],
    )
    res = runner.invoke(
        app, ["decision", "withdraw", "decision-way", "--reason", "moot", "-C", str(root)]
    )
    assert res.exit_code == 0, res.output
    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "READY"


def test_decision_block_and_unblock(root: Path) -> None:
    runner.invoke(app, ["decision", "add", "Q", "--slug", "q1", "-C", str(root)])
    res = runner.invoke(
        app, ["decision", "block", "decision-q1", "--tasks", "S1-P1-T1", "-C", str(root)]
    )
    assert res.exit_code == 0, res.output
    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "AWAITING_DECISION"

    res = runner.invoke(
        app, ["decision", "unblock", "decision-q1", "--tasks", "S1-P1-T1", "-C", str(root)]
    )
    assert res.exit_code == 0, res.output
    task = json.loads(
        runner.invoke(app, ["task", "get", "S1-P1-T1", "--json", "-C", str(root)]).stdout
    )
    assert task["state"] == "READY"


def test_render_a_decision(root: Path) -> None:
    runner.invoke(
        app,
        [
            "decision",
            "add",
            "Which way?",
            "--slug",
            "way",
            "--option",
            "a|Do X",
            "--recommend",
            "a",
            "-C",
            str(root),
        ],
    )
    res = runner.invoke(app, ["render", "decision-way", "-C", str(root)])
    assert res.exit_code == 0, res.output
    assert "Which way?" in res.output
    assert "Do X" in res.output
    assert "recommended" in res.output


def test_attach_detach_and_attachments_check(root: Path) -> None:
    project_file = root / "shot.png"
    project_file.write_bytes(b"png-bytes")

    res = runner.invoke(app, ["attach", "S1-P1-T1", str(project_file), "-C", str(root)])
    assert res.exit_code == 0, res.output

    listed = json.loads(
        runner.invoke(app, ["attachments", "S1-P1-T1", "--check", "--json", "-C", str(root)]).stdout
    )
    assert len(listed) == 1
    assert listed[0]["source"]["state"] == "fresh"
    asset_name = listed[0]["asset"]
    assert (root / ".taskmanager" / "assets" / asset_name).exists()

    res = runner.invoke(app, ["detach", "S1-P1-T1", asset_name, "-C", str(root)])
    assert res.exit_code == 0, res.output
    assert not (root / ".taskmanager" / "assets" / asset_name).exists()
    assert (
        json.loads(
            runner.invoke(app, ["attachments", "S1-P1-T1", "--json", "-C", str(root)]).stdout
        )
        == []
    )


def test_decision_add_unknown_recommend_exits_nonzero(root: Path) -> None:
    res = runner.invoke(
        app,
        [
            "decision",
            "add",
            "Q",
            "--slug",
            "q1",
            "--option",
            "a|A",
            "--recommend",
            "nope",
            "-C",
            str(root),
        ],
    )
    assert res.exit_code != 0


def test_a_decisions_json_carries_its_stored_status_and_no_step_or_cycle_fields(
    root: Path,
) -> None:
    runner.invoke(app, ["decision", "add", "Q1", "--slug", "q1", "-C", str(root)])
    [row] = json.loads(runner.invoke(app, ["decision", "list", "--json", "-C", str(root)]).stdout)
    got = json.loads(
        runner.invoke(app, ["decision", "get", "decision-q1", "--json", "-C", str(root)]).stdout
    )
    for payload in (row, got):
        assert not {"review", "fix", "merge"} & payload.keys()
        assert (payload["status"], payload["state"]) == ("OPEN", "OPEN")
        assert "phase" not in payload
    table = runner.invoke(app, ["decision", "list", "-C", str(root)]).stdout
    assert "Open" in table
