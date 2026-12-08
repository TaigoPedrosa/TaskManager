"""Every verification row the plan guide teaches names its own test files and sets no limit tm applies."""

import re
import shlex
from importlib.resources import files

import pytest
import yaml

from taskmanager.engine.rows import broken_rule

EXAMPLE_BLOCK = re.compile(r"<!-- tm:example -->\s*```yaml\n(.*?)```", re.DOTALL)
TEST_FILE = re.compile(r"(^|/)test_\w+\.py(::\S+)?$")


def row_problem(command: str, declared_files: list[str]) -> str | None:
    """The first rule a row breaks, or None; the rules tm refuses at import come from tm itself."""
    found = broken_rule(command, declared_files)
    if found is not None:
        return f"{found.rule}: {found.token}"
    words = shlex.split(command)
    if not any(TEST_FILE.search(w) for w in words):
        return "names no test file"
    return None


def _example_rows() -> list[tuple[str, list[str]]]:
    guide = files("taskmanager").joinpath("guides/plan.md").read_text(encoding="utf-8")
    document = yaml.safe_load(EXAMPLE_BLOCK.search(guide).group(1))
    return [
        (v["expected_pattern"], task["frontmatter"]["declared_files"])
        for plan in document["plans"]
        for task in plan["tasks"]
        for v in task["verifications"]
        if v["type"] == "test_command"
    ]


def test_every_test_command_in_the_plan_guides_example_names_its_own_test_files() -> None:
    rows = _example_rows()
    assert rows
    assert [(c, p) for c, d in rows if (p := row_problem(c, d))] == []


DECLARED = ["src/a.py", "tests/a/test_x.py"]


@pytest.mark.parametrize(
    ("command", "problem"),
    [
        ("pytest -p no:xdist tests/a/test_x.py -q", None),
        ("pytest tests/a/test_x.py::test_y", None),
        ("pytest -q", "names no test file"),
        ("pytest tests/a", "names a directory or glob of test paths: tests/a"),
        ("pytest tests/a/test_*.py", "names a directory or glob of test paths: tests/a/test_*.py"),
        (
            "pytest $(ls tests/a/test_x.py)",
            "holds a command substitution other than $(mktemp -d): $(ls tests/a/test_x.py)",
        ),
        ("pytest -n 8 tests/a/test_x.py", "runs tests in parallel: -n"),
        ("timeout 400 pytest tests/a/test_x.py", "sets its own timeout: timeout 400"),
        (
            "systemd-run --scope pytest tests/a/test_x.py",
            "wraps itself in systemd-run: systemd-run",
        ),
        (
            "pytest tests/b/test_y.py",
            "names a test path outside its task's declared_files: tests/b/test_y.py",
        ),
    ],
)
def test_row_problem_names_the_rule_a_command_breaks(command: str, problem: str | None) -> None:
    assert row_problem(command, DECLARED) == problem
