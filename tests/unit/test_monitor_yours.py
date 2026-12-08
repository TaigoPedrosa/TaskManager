from datetime import UTC, datetime, timedelta
from pathlib import Path

from claims_estate import make_estate

from taskmanager.cli.commands.monitor import _REARM
from taskmanager.core.models import LedgerEvent
from taskmanager.engine.monitor import Monitor

NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


class Clock:
    def now(self) -> datetime:
        return NOW

    def sleep(self, seconds: float) -> None:
        pass


def _names(lines: list[str]) -> list[str]:
    return [line.split(" ")[0] for line in lines]


def test_a_sessions_own_decision_events_print_before_every_other_line(estate: Path) -> None:
    claims = make_estate(estate)
    ops = claims.ops
    ops.actor = "cli"
    before = 0
    mine = ops.add_decision("mine?", raised_by="s1")
    other = ops.add_decision("theirs?", raised_by="s2")
    ops.ledger_repo.append(
        LedgerEvent(
            actor_id="cli",
            command="config set",
            target_id="config",
            payload={"key": "a"},
            timestamp=NOW,
        )
    )
    ops.answer_decision(other, text="no")
    ops.ledger_repo.append(
        LedgerEvent(
            actor_id="cli",
            command="config set",
            target_id="config",
            payload={"key": "b"},
            timestamp=NOW + timedelta(seconds=1),
        )
    )
    ops.answer_decision(mine, text="yes")

    monitor = Monitor(claims, Clock(), lambda: 0)
    lines = monitor.batch(before, None, "s1").lines
    assert _names(lines) == [
        "decision_add",
        "decision_answer",
        "decision_add",
        "config",
        "decision_answer",
        "config",
    ]
    assert lines[0].startswith(f"decision_add {mine} ")
    assert lines[1].startswith(f"decision_answer {mine} ")
    assert lines[2].startswith(f"decision_add {other} ")
    assert lines[4].startswith(f"decision_answer {other} ")

    plain = Monitor(claims, Clock(), lambda: 0).batch(before, None).lines
    assert _names(plain) == [
        "decision_add",
        "decision_add",
        "config",
        "decision_answer",
        "config",
        "decision_answer",
    ]


def test_the_rearm_line_says_to_act_on_every_line_above() -> None:
    assert "every line above" in _REARM
