import json
from pathlib import Path

import pytest
from support.clock import FakeClock
from typer.testing import CliRunner

from taskmanager.cli.commands import monitor
from taskmanager.cli.main import app

runner = CliRunner()
SENTINEL = "config set config key=verify_timeout"


class Clock(FakeClock):
    def sleep(self, seconds: float) -> None:
        self.advance(seconds)


class Estate:
    def __init__(self, root: Path) -> None:
        self.root = root

    def tm(self, *args: str) -> None:
        res = runner.invoke(app, [*args, "-C", str(self.root)])
        assert res.exit_code == 0, res.output

    def monitor(self, *args: str) -> list[str]:
        res = runner.invoke(app, ["monitor", *args, "-C", str(self.root)])
        assert res.exit_code == 0, res.output
        return res.stdout.splitlines()

    def session_file(self, session: str) -> Path:
        return self.root / ".taskmanager" / "monitor" / f"{session}.json"

    def stored(self, session: str) -> dict[str, object]:
        return json.loads(self.session_file(session).read_text())

    def seed(self, session: str, scope: list[str]) -> None:
        file = self.session_file(session)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps({"after": 0, "specs": scope, "due": []}))


@pytest.fixture(name="estate")
def estate_fixture(fresh_estate: Path, monkeypatch: pytest.MonkeyPatch) -> Estate:
    clock = Clock()
    monkeypatch.setattr(monitor, "SystemClock", lambda: clock)
    monkeypatch.setattr(monitor, "ledger_changes", lambda _claims: lambda: 0)
    found = Estate(fresh_estate)
    for spec in ("A", "B"):
        found.tm("spec", "add", spec, "--slug", spec, "--no-review", "--no-fix")
        found.tm("plan", "add", spec, "--spec", spec, "--slug", "P1", "--no-review", "--no-fix")
        found.tm(
            "task", "add", "T", "--plan", f"{spec}-P1", "--slug", "T",
            "--no-review", "--no-fix",
        )  # fmt: skip
    return found


def answer_on_b(estate: Estate, session: str) -> str:
    estate.tm(
        "decision", "add", "Which one?", "--slug", "d1", "--option", "a|A|x|none",
        "--blocks", "B-P1-T", "--raised-by", session,
    )  # fmt: skip
    estate.tm("decision", "answer", "decision-d1", "--option", "a")
    return "decision_answer decision-d1 option=a effect=none affected=[]"


def test_a_run_with_a_spec_stores_the_cursor_and_due_lines_only(estate: Estate) -> None:
    lines = estate.monitor("--session", "S", "--after", "0", "--spec", "A")
    assert lines[-1].endswith(" --spec A")
    cursor = int(next(line for line in lines if line.startswith("cursor ")).split()[1])
    assert estate.stored("S") == {"after": cursor, "due": []}


def test_a_later_run_with_no_spec_reads_the_whole_estate(estate: Estate) -> None:
    estate.monitor("--session", "S", "--after", "0", "--spec", "A")
    printed = answer_on_b(estate, "S")
    estate.tm("config", "set", "verify_timeout", "30")
    lines = estate.monitor("--session", "S")
    assert printed in lines
    assert "--spec" not in lines[-1]


@pytest.mark.parametrize("scope", [["A"], []])
def test_a_stored_scope_is_ignored_and_dropped(estate: Estate, scope: list[str]) -> None:
    estate.seed("S", scope)
    printed = answer_on_b(estate, "other")
    estate.tm("config", "set", "verify_timeout", "30")
    assert printed in estate.monitor("--session", "S")
    assert "specs" not in estate.stored("S")


def test_a_run_given_a_spec_prints_a_row_on_its_node_and_not_one_on_another(
    estate: Estate,
) -> None:
    estate.tm("task", "update", "A-P1-T", "--priority", "60")
    estate.tm("task", "update", "B-P1-T", "--priority", "61")
    estate.tm("config", "set", "verify_timeout", "30")
    lines = estate.monitor("--after", "0", "--spec", "A")
    assert "task update A-P1-T priority=60" in lines
    assert not any("B-P1-T" in line for line in lines)
