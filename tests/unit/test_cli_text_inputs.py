"""Free text reaches tm from a file, and a section is read with its key as its own argument."""

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from taskmanager.cli.commands import task_release
from taskmanager.cli.main import app
from taskmanager.core.status import Status

runner = CliRunner()
TEXT = 'a "quoted" title with $VARS and `ticks`\nand a second line'


@pytest.fixture(name="root")
def root_fixture(fresh_estate: Path) -> Path:
    return fresh_estate


def tm(root: Path, *args: str, code: int = 0) -> str:
    res = runner.invoke(app, [*args, "-C", str(root)])
    assert res.exit_code == code, res.output
    return res.output


def write(root: Path, text: str = TEXT) -> Path:
    file = root.parent / "text.txt"
    file.write_text(text, encoding="utf-8")
    return file


def titles(root: Path, kind: str) -> list[str]:
    return [row["title"] for row in json.loads(tm(root, kind, "list", "--json"))]


def build(root: Path) -> None:
    tm(root, "spec", "add", "S", "--slug", "S1")
    tm(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")


def test_section_get_takes_the_key_as_its_own_argument(root: Path) -> None:
    build(root)
    tm(root, "section", "set", "S1:notes", "body text")

    split = runner.invoke(app, ["section", "get", "S1", "notes", "-C", str(root)])
    joined = runner.invoke(app, ["section", "get", "S1:notes", "-C", str(root)])

    assert split.exit_code == 0, split.output
    assert split.stdout == joined.stdout == "body text"


def test_section_get_refuses_a_key_given_twice(root: Path) -> None:
    build(root)

    out = tm(root, "section", "get", "S1:notes", "notes", code=2)

    assert "not both" in out


def test_section_get_of_an_unknown_node_exits_1_naming_it(root: Path) -> None:
    out = tm(root, "section", "get", "NOPE", "notes", code=1)

    assert "NOPE" in out


def test_section_get_of_an_unknown_section_still_exits_1(root: Path) -> None:
    build(root)

    out = tm(root, "section", "get", "S1", "missing", code=1)

    assert "missing" in out


def test_section_get_of_a_known_node_without_sections_exits_0(root: Path) -> None:
    build(root)

    assert "No sections found" in tm(root, "section", "get", "S1")


@pytest.mark.parametrize(
    ("add", "kind"),
    [
        (("spec", "add", "--slug", "T1"), "spec"),
        (("plan", "add", "--spec", "S1", "--slug", "T2"), "plan"),
        (("task", "add", "--plan", "S1-P1", "--slug", "T3"), "task"),
    ],
)
def test_a_title_file_names_the_node_as_the_inline_title_does(
    root: Path, add: tuple[str, ...], kind: str
) -> None:
    build(root)
    file = write(root)

    tm(root, *add, "--title-file", str(file))

    assert TEXT in titles(root, kind)


@pytest.mark.parametrize(
    "add",
    [
        ("spec", "add"),
        ("plan", "add", "--spec", "S1"),
        ("task", "add", "--plan", "S1-P1"),
    ],
)
def test_a_title_given_inline_and_from_a_file_is_refused_naming_both(
    root: Path, add: tuple[str, ...]
) -> None:
    build(root)
    file = write(root)

    out = tm(root, *add, "inline", "--title-file", str(file), code=2)

    assert "the title" in out
    assert "--title-file" in out


@pytest.mark.parametrize(
    "add",
    [
        ("spec", "add"),
        ("plan", "add", "--spec", "S1"),
        ("task", "add", "--plan", "S1-P1"),
        ("decision", "add"),
    ],
)
def test_a_missing_title_or_question_is_refused(root: Path, add: tuple[str, ...]) -> None:
    build(root)

    out = tm(root, *add, code=2)

    assert "file" in out


def test_a_question_file_raises_the_decision_with_its_text(root: Path) -> None:
    file = write(root)

    tm(root, "decision", "add", "--question-file", str(file), "--slug", "Q")

    assert json.loads(tm(root, "decision", "list", "--json"))[0]["title"] == TEXT


def test_a_question_given_inline_and_from_a_file_is_refused_naming_both(root: Path) -> None:
    out = tm(root, "decision", "add", "inline", "--question-file", str(write(root)), code=2)

    assert "the question" in out
    assert "--question-file" in out


class FakeClaims:
    def __init__(self) -> None:
        self.blockers: list[Any] = []

    def release(self, node_id: str, **kwargs: Any) -> Status:
        self.blockers.append(kwargs["blocked"])
        return Status.READY


@pytest.fixture(name="claims")
def claims_fixture(monkeypatch: pytest.MonkeyPatch) -> FakeClaims:
    fake = FakeClaims()
    monkeypatch.setattr(task_release, "_claims", lambda root, agent: fake)
    return fake


def test_a_decision_file_is_the_question_a_blocked_release_waits_on(
    root: Path, claims: FakeClaims
) -> None:
    tm(root, "task", "release", "X", "--blocked", "--decision-file", str(write(root)))

    assert claims.blockers[0].decision.question == TEXT


def test_a_decision_given_inline_and_from_a_file_is_refused_naming_both(
    root: Path, claims: FakeClaims
) -> None:
    out = tm(
        root,
        *("task", "release", "X", "--blocked", "--decision", "inline"),
        *("--decision-file", str(write(root))),
        code=2,
    )

    assert "--decision or --decision-file" in out
    assert claims.blockers == []


def test_a_decision_file_without_blocked_is_refused(root: Path, claims: FakeClaims) -> None:
    out = tm(root, "task", "release", "X", "--decision-file", str(write(root)), code=2)

    assert "--decision-file" in out
    assert claims.blockers == []
