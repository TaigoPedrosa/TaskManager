from datetime import UTC, datetime
from pathlib import Path

import pytest
from claims_estate import make_estate
from typer.testing import CliRunner

from taskmanager.cli.app import app
from taskmanager.cli.commands import monitor
from taskmanager.core.models import LedgerEvent
from taskmanager.engine.monitor import Monitor

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


class Clock:
    def now(self) -> datetime:
        return NOW

    def sleep(self, seconds: float) -> None:
        pass


def test_a_decision_answered_in_its_own_batch_prints_as_answered_with_its_option(
    estate: Path,
) -> None:
    claims = make_estate(estate)
    ops = claims.ops
    ops.actor = "cli"
    decision = ops.add_decision("ship?", options=["a|Ship|now", "b|Wait|later"])
    ops.answer_decision(decision, option="b")

    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None).lines

    assert lines[0] == f'decision_add {decision} status=answered option=b "ship?"'


def test_a_custom_answer_prints_answered_without_an_option(estate: Path) -> None:
    claims = make_estate(estate)
    claims.ops.actor = "cli"
    decision = claims.ops.add_decision("ship?")
    claims.ops.answer_decision(decision, text="later")

    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None).lines

    assert lines[0] == f'decision_add {decision} status=answered "ship?"'


def test_a_withdrawn_decision_prints_as_withdrawn(estate: Path) -> None:
    claims = make_estate(estate)
    claims.ops.actor = "cli"
    decision = claims.ops.add_decision("ship?")
    claims.ops.withdraw_decision(decision)

    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None).lines

    assert lines[0] == f'decision_add {decision} status=withdrawn "ship?"'


def test_a_decision_still_open_prints_unchanged(estate: Path) -> None:
    claims = make_estate(estate)
    claims.ops.actor = "cli"
    decision = claims.ops.add_decision("ship?")

    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None).lines

    assert lines == [f'decision_add {decision} "ship?"']


def test_a_decision_row_whose_node_is_gone_prints_as_the_row_says(estate: Path) -> None:
    claims = make_estate(estate)
    claims.ops.ledger_repo.append(
        LedgerEvent(
            actor_id="cli",
            command="decision_add",
            target_id="missing",
            payload={"question": "q"},
            timestamp=NOW,
        )
    )

    assert Monitor(claims, Clock(), lambda: 0).batch(0, None).lines == ['decision_add missing "q"']


def test_a_session_reads_the_sweep_rows_its_own_discovery_wrote_and_not_its_other_rows(
    estate: Path,
) -> None:
    claims = make_estate(estate)
    for command in ("lease sweep", "job land", "task release"):
        claims.ops.ledger_repo.append(
            LedgerEvent(
                actor_id="wave-1",
                command=command,
                target_id="T1",
                payload={"to": "READY"},
                timestamp=NOW,
            )
        )

    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None, "wave-1").lines

    assert lines == ["lease sweep T1 to=READY"]


def test_a_session_with_a_stored_cursor_prints_start_before_its_batch(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = make_estate(estate)
    monkeypatch.setattr(monitor, "SystemClock", Clock)
    monkeypatch.setattr(monitor, "ledger_changes", lambda _claims: lambda: 0)
    runner = CliRunner()
    first = runner.invoke(app, ["monitor", "--session", "s1", "-C", str(estate)])
    assert first.stdout.startswith("start\n")
    claims.ops.ledger_repo.append(
        LedgerEvent(
            actor_id="cli",
            command="config set",
            target_id="config",
            payload={"key": "a"},
            timestamp=NOW,
        )
    )

    again = runner.invoke(app, ["monitor", "--session", "s1", "-C", str(estate)])

    assert again.stdout.startswith("start\nconfig set config key=a\n")


def test_a_run_without_a_session_prints_no_start_line_past_its_after(
    estate: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = make_estate(estate)
    monkeypatch.setattr(monitor, "SystemClock", Clock)
    monkeypatch.setattr(monitor, "ledger_changes", lambda _claims: lambda: 0)
    claims.ops.ledger_repo.append(
        LedgerEvent(
            actor_id="cli",
            command="config set",
            target_id="config",
            payload={"key": "a"},
            timestamp=NOW,
        )
    )

    result = CliRunner().invoke(app, ["monitor", "--after", "0", "-C", str(estate)])

    assert result.stdout.startswith("config set config key=a\n")
