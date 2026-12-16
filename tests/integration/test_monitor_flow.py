import json
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import Result
from support.clock import FakeClock
from support.closing import closed_with_test
from typer.testing import CliRunner

from integration.flow_estate import quick_tm  # noqa: F401
from taskmanager.cli.commands import monitor
from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.core.models import LedgerEvent

REARM = "re-arm: act on every line above, then run next: in the background\n"

# The console entry with its settle window shut: the batch it prints is the same, two seconds sooner.
TM = [
    sys.executable,
    "-c",
    "import taskmanager.cli.commands.monitor as monitor; from taskmanager.cli.main import main; monitor._ONCE_SETTLE_SECONDS = 0; main()",
]
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*args, "-C", str(root)])


def complete_row(root: Path, node: str, clock: FakeClock) -> int:
    event = LedgerEvent(
        actor_id="agent",
        command="task complete",
        target_id=node,
        payload={},
        timestamp=clock.now(),
    )
    closed_with_test(_claims(root)).ops.ledger_repo.append(event)
    assert event.id is not None
    return event.id


def cursor_file(root: Path, session: str) -> Path:
    return root / ".taskmanager" / "monitor" / f"{session}.json"


class _MonitorClock(FakeClock):
    def sleep(self, seconds: float) -> None:
        self.advance(seconds)


@pytest.fixture(name="root")
def root_fixture(estate: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(monitor, "SystemClock", _MonitorClock)
    started = tm(estate, "monitor", "--session", "S")
    assert started.exit_code == 0, started.output
    assert started.stdout.startswith("start\ncursor ")
    assert f"\n{REARM}next: tm monitor --session S --after " in started.stdout
    return estate


def test_a_subprocess_prints_the_row_the_cursor_and_the_next_command_and_stores_the_cursor(
    root: Path, clock: FakeClock
) -> None:
    row = complete_row(root, "S1-P1-a", clock)
    res = subprocess.run(
        [*TM, "monitor", "--session", "S", "-C", str(root)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == (
        f"start\ntask complete S1-P1-a\ncursor {row}\n{REARM}next: tm monitor --session S --after {row}\n"
    )
    assert json.loads(cursor_file(root, "S").read_text())["after"] == row


def test_a_session_resumes_the_batch_a_dying_process_printed_and_next_reads_only_later_rows(
    root: Path, clock: FakeClock
) -> None:
    first = complete_row(root, "S1-P1-a", clock)
    # A directory where the cursor's temp file goes makes the store fail after the batch is
    # printed: the process dies between printing and persisting.
    blocker = cursor_file(root, "S").with_suffix(".tmp")
    blocker.mkdir()
    died = tm(root, "monitor", "--session", "S")
    assert died.exit_code == 1
    assert f"start\ntask complete S1-P1-a\ncursor {first}\n" in died.stdout
    blocker.rmdir()

    again = tm(root, "monitor", "--session", "S")
    assert again.exit_code == 0, again.output
    assert again.stdout == died.stdout

    second = complete_row(root, "S1-P1-b", clock)
    next_line = again.stdout.splitlines()[-1].removeprefix("next: tm ")
    resumed = tm(root, *next_line.split())
    assert resumed.exit_code == 0, resumed.output
    assert resumed.stdout == (
        f"start\ntask complete S1-P1-b\ncursor {second}\n{REARM}next: tm monitor --session S --after {second}\n"
    )
