import json
import sqlite3
from pathlib import Path

import pytest
from click.testing import Result
from support.repos import copy_repo
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.engine.rows import broken_rule, row_refusal

runner = CliRunner()
DECLARED = ["tests/unit/test_a.py", "tests/web/b.test.mjs", "src/a.py"]
CHECKOUT = (
    'd=$(mktemp -d) && trap \'rm -rf "$d"\' EXIT && git -C . archive "${TM_VERIFY_REF:-HEAD}" '
    '| tar -x -C "$d" && cd "$d" && '
)


@pytest.mark.parametrize(
    ("command", "rule", "token"),
    [
        ("echo $(date)", "holds a command substitution other than $(mktemp -d)", "$(date)"),
        ("echo `date`", "holds a command substitution other than $(mktemp -d)", "`"),
        ("systemd-run --scope pytest tests/unit/test_a.py", "wraps itself in systemd-run", None),
        ("timeout 60 uv run pytest tests/unit/test_a.py", "sets its own timeout", "timeout 60"),
        ("cd x && timeout -k 5 1m true", "sets its own timeout", "timeout 1m"),
        ("uv run pytest -n 4 tests/unit/test_a.py", "runs tests in parallel", "-n"),
        ("uv run pytest -n4 tests/unit/test_a.py", "runs tests in parallel", "-n4"),
        ("uv run pytest -nauto tests/unit/test_a.py", "runs tests in parallel", "-nauto"),
        ("python -m pytest --dist loadgroup tests/unit/test_a.py", "runs tests in parallel", None),
        (
            "node --test --test-concurrency=4 tests/web/b.test.mjs",
            "runs tests in parallel",
            "--test-concurrency=4",
        ),
        (
            "node --test --test-concurrency 2 tests/web/b.test.mjs",
            "runs tests in parallel",
            "--test-concurrency",
        ),
        (
            "uv run pytest tests/unit/test_other.py",
            "names a test path outside its task's declared_files",
            "tests/unit/test_other.py",
        ),
        (
            "node --test web/other.test.mjs",
            "names a test path outside its task's declared_files",
            "web/other.test.mjs",
        ),
        ("uv run pytest tests/unit", "names a directory or glob of test paths", "tests/unit"),
        (
            "uv run pytest tests/unit/test_*.py",
            "names a directory or glob of test paths",
            "tests/unit/test_*.py",
        ),
        (
            "node --test 'tests/**/*.test.mjs'",
            "names a directory or glob of test paths",
            "tests/**/*.test.mjs",
        ),
    ],
)
def test_each_broken_rule_names_itself_and_its_token(
    command: str, rule: str, token: str | None
) -> None:
    found = broken_rule(command, DECLARED)

    assert found is not None
    assert found.rule == rule
    assert token is None or found.token == token


@pytest.mark.parametrize(
    "command",
    [
        CHECKOUT + "uv run pytest -p no:xdist -q tests/unit/test_a.py",
        CHECKOUT + "uv run pytest tests/unit/test_other.py::test_one",
        CHECKOUT + "uv run pytest -k fast tests/unit/test_other.py",
        CHECKOUT + "node --test --test-concurrency=1 tests/web/b.test.mjs",
        CHECKOUT + "uv run pytest tests/unit/test_a.py | tail -n 40",
        CHECKOUT + "uv run pytest tests/unit/test_a.py && sed -n 1,5p out.txt",
        "git -C . grep -qE 'def f' \"${TM_VERIFY_REF:-origin/main}\" -- src/a.py",
        "true",
    ],
)
def test_a_row_that_keeps_the_rule_is_accepted(command: str) -> None:
    assert broken_rule(command, DECLARED) is None


def test_the_refusal_reads_label_rule_and_token() -> None:
    assert row_refusal("fast", "timeout 9 true", DECLARED) == (
        "row rule: fast: sets its own timeout: timeout 9"
    )
    assert row_refusal("fast", "true", DECLARED) is None


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "estate"
    root.mkdir()
    assert runner.invoke(app, ["init", "-C", str(root)]).exit_code == 0
    copy_repo(tmp_path / "core.git", root / "core")
    for args in (
        ("config", "set", "repos.core.gates.main.command", "true"),
        ("config", "set", "repos.core.gates.main.failing_pattern", r"^(FAIL \S+)$"),
        ("spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix"),
        ("plan", "add", "P", "--spec", "S1", "--slug", "P1"),
        (
            *("task", "add", "T", "--plan", "S1-P1", "--slug", "t", "--repo", "core"),
            *("--set", 'declared_files=["tests/unit/test_a.py"]'),
        ),
    ):
        done = runner.invoke(app, [*args, "-C", str(root)])
        assert done.exit_code == 0, done.output
    return root


def _document(command: str) -> dict[str, object]:
    return {
        "spec": {"id": "S2", "title": "S2"},
        "plans": [
            {
                "id": "S2-P",
                "title": "P",
                "tasks": [
                    {
                        "id": "S2-P-t",
                        "title": "t",
                        "target_repo": "core",
                        "frontmatter": {"declared_files": ["tests/unit/test_a.py"]},
                        "verifications": [
                            {
                                "type": "test_command",
                                "target_path": "the-row",
                                "expected_pattern": command,
                            }
                        ],
                    }
                ],
            }
        ],
    }


def _import(root: Path, command: str) -> Result:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(_document(command)), encoding="utf-8")
    return runner.invoke(app, ["import", "-f", str(path), "-C", str(root)])


def test_import_refuses_a_breaking_row_and_writes_nothing(tmp_path: Path) -> None:
    root = _root(tmp_path)

    done = _import(root, "timeout 60 uv run pytest tests/unit/test_a.py")

    assert done.exit_code != 0
    assert "row rule: the-row: sets its own timeout: timeout 60" in done.output
    assert runner.invoke(app, ["task", "get", "S2-P-t", "-C", str(root)]).exit_code != 0


def test_import_accepts_the_checkout_form_over_its_own_files(tmp_path: Path) -> None:
    root = _root(tmp_path)

    done = _import(root, CHECKOUT + "uv run pytest -p no:xdist tests/unit/test_a.py::test_x")

    assert done.exit_code == 0, done.output


def test_verify_add_refuses_the_same_row_with_the_same_message(tmp_path: Path) -> None:
    root = _root(tmp_path)
    args = ["verify", "add", "S1-P1-t", "-t", "test_command", "--target", "lbl", "-C", str(root)]

    refused = runner.invoke(app, [*args, "--pattern", "uv run pytest -n 2 tests/unit/test_a.py"])
    accepted = runner.invoke(app, [*args, "--pattern", "uv run pytest tests/unit/test_a.py"])

    assert refused.exit_code != 0
    assert "row rule: lbl: runs tests in parallel: -n" in refused.output
    assert accepted.exit_code == 0, accepted.output


def test_a_stored_breaking_row_holds_discovery_and_refuses_the_claim(tmp_path: Path) -> None:
    root = _root(tmp_path)
    added = runner.invoke(
        app,
        [*("verify", "add", "S1-P1-t", "-t", "test_command", "--target", "lbl"), "-C", str(root)]
        + ["--pattern", "uv run pytest tests/unit/test_a.py"],
    )
    assert added.exit_code == 0, added.output
    with sqlite3.connect(root / ".taskmanager" / "state.db") as db:
        db.execute(
            "UPDATE node_verifications SET expected_pattern = ? WHERE target_path = 'lbl'",
            ("timeout 60 uv run pytest tests/unit/test_a.py",),
        )
    reason = "row rule: lbl: sets its own timeout: timeout 60"

    found = runner.invoke(app, ["wave", "discover", "--session", "s", "-C", str(root)])
    start = runner.invoke(
        app,
        [*("task", "start", "S1-P1-t", "--agent", "a", "--session", "s"), "-C", str(root)],
    )

    first = json.loads(found.stdout.split("\n")[0])
    assert first["chosen"] == []
    assert any(reason in held for held in first["held"])
    assert reason in start.output
