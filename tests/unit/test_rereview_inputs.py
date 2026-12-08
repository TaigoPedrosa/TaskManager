"""A re-review claim names the findings answered since the last verdict, and a review closed
without a verdict flag takes the verdict its open blocking findings imply."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import copied
from support.owned import owned_args
from typer.testing import CliRunner

from taskmanager.cli.main import app

TASK = "S1-P1-a"
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    ok(root, "task", "add", "a", "--plan", "S1-P1", "--slug", "a")
    ok(root, "task", "update", TASK, "--repo", "core")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return copied("rereview-inputs", build, tmp_path / "estate")


def claim(root: Path, agent: str) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", TASK, "--agent", agent, "--session", "s").stdout
    )
    return step


def outcome(root: Path) -> str:
    return str(json.loads(ok(root, "task", "get", TASK, "--json").stdout)["outcome"])


def add(root: Path, severity: str, at: str) -> None:
    ok(root, "finding", "add", TASK, "--at", at, "--breaks", "b", severity)


def committed(root: Path, worktree: str, name: str) -> str:
    path = Path(worktree)
    (path / name).write_text(f"{name} = True\n")
    git(path, "add", name)
    git(path, "commit", "-q", "-m", f"change {name}")
    declared = json.loads(ok(root, "task", "get", TASK, "--json").stdout)["declared_files"]
    ok(root, "task", "update", TASK, "--set", f"declared_files={json.dumps([*declared, name])}")
    return git(path, "rev-parse", "HEAD")


def implemented(root: Path) -> None:
    """`TASK` implemented: the step's work committed on its branch, then closed."""
    step = claim(root, "impl")
    assert step["action"] == "implement"
    git(Path(step["worktree"]), "commit", "-q", "--allow-empty", "-m", "work")
    ok(root, "task", "complete", TASK)


def rejected(root: Path) -> None:
    """`TASK` implemented and rejected by a review with two blocking findings."""
    implemented(root)
    assert claim(root, "rev-1")["action"] == "review"
    add(root, "--blocking", "core/a.py:read")
    add(root, "--blocking", "core/a.py:write")
    ok(root, "task", "review", TASK, "--reject")


def fixed(root: Path, name: str, *, close: tuple[int, ...], dispute: tuple[int, ...]) -> None:
    worktree = claim(root, f"fix-{name}")["worktree"]
    for n in close:
        ok(root, "finding", "close", TASK, str(n), "--commit", committed(root, worktree, name))
    for n in dispute:
        ok(root, "finding", "dispute", TASK, str(n), "--evidence", "the caller scopes it")
    ok(root, "task", "complete", TASK)


def test_a_rereview_claim_names_the_findings_answered_since_the_last_verdict(root: Path) -> None:
    rejected(root)
    fixed(root, "a1.py", close=(1,), dispute=(2,))

    step = claim(root, "rev-2")

    assert (step["action"], step["answered_since_verdict"]) == ("review", [1, 2])


def test_a_rereview_claim_leaves_out_what_an_earlier_verdict_read(root: Path) -> None:
    rejected(root)
    fixed(root, "a1.py", close=(1,), dispute=(2,))
    assert claim(root, "rev-2")["action"] == "review"
    ok(root, "finding", "reopen", TASK, "2")
    ok(root, "task", "review", TASK, "--reject")
    step = claim(root, "next")
    while step["action"] != "fix":
        if step["action"] == "investigate":
            ok(
                root,
                "section",
                "set",
                f"{TASK}:acceptance",
                "--content",
                "- the dispute is read again",
            )
            ok(root, "task", "complete", TASK)
        step = claim(root, "next")
    ok(root, "finding", "dispute", TASK, "2", "--evidence", "the caller scopes it")
    ok(root, "task", "complete", TASK)

    assert claim(root, "rev-3")["answered_since_verdict"] == [2]


def test_a_first_review_claim_carries_no_answered_list(root: Path) -> None:
    implemented(root)

    step = claim(root, "rev-1")

    assert (step["action"], "answered_since_verdict" in step) == ("review", False)


def test_a_finding_opened_again_before_the_verdict_is_not_answered(root: Path) -> None:
    rejected(root)
    fixed(root, "a1.py", close=(1,), dispute=(2,))
    assert claim(root, "rev-2")["action"] == "review"
    ok(root, "finding", "reopen", TASK, "2")
    ok(root, "task", "release", TASK, "--blocked", "--needs", "later", "--command", "true")

    assert claim(root, "rev-3")["answered_since_verdict"] == [1]


def test_review_without_a_flag_rejects_while_a_blocking_finding_is_open(root: Path) -> None:
    implemented(root)
    assert claim(root, "rev-1")["action"] == "review"
    add(root, "--blocking", "core/a.py:read")

    ok(root, "task", "review", TASK)

    assert outcome(root) == "reject"


def test_review_without_a_flag_approves_when_nothing_blocks(root: Path) -> None:
    implemented(root)
    assert claim(root, "rev-1")["action"] == "review"

    ok(root, "task", "review", TASK, "--clean")

    assert outcome(root) == "approve"


def test_a_flag_that_contradicts_the_findings_is_still_refused(root: Path) -> None:
    implemented(root)
    assert claim(root, "rev-1")["action"] == "review"
    add(root, "--blocking", "core/a.py:read")

    res = tm(root, "task", "review", TASK, "--approve")

    assert res.exit_code != 0
    assert "open blocking findings" in res.output


def test_both_verdict_flags_are_refused(root: Path) -> None:
    res = tm(root, "task", "review", TASK, "--approve", "--reject")

    assert res.exit_code != 0
    assert "at most one" in " ".join(res.output.split())
