"""A `test_command` row stores its own start and wall seconds, and `tm verify list` and
`tm task get --json` show them; a row the budget never started has neither."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, gated, make_estate, unsynced  # noqa: F401
from support.clock import FakeClock
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.claims import Claims
from taskmanager.engine.config import ProjectConfig
from taskmanager.engine.verification import SystemClock, VerificationEngine

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()

ROW_SECONDS = 2.5
START = "2030-01-01T00:00:00Z"


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """The engine's rows read this clock, and each `test_command` takes ROW_SECONDS on it."""
    fake = FakeClock()
    monkeypatch.setattr(SystemClock, "now", lambda self: fake.now())
    monkeypatch.setattr(SystemClock, "monotonic", lambda self: fake.monotonic())
    ran = VerificationEngine._run_test_command

    def run(self: VerificationEngine, *args: Any, **kwargs: Any) -> Any:
        row = ran(self, *args, **kwargs)
        fake.advance(ROW_SECONDS)
        return row

    monkeypatch.setattr(VerificationEngine, "_run_test_command", run)
    return fake


def estate(tmp_path: Path, config: ProjectConfig | None = None) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path, config=config or gated("api"))
    add(claims, "T1", checks=False)
    return claims, tmp_path / "estate"


def command(claims: Claims, name: str) -> NodeVerification:
    row = NodeVerification(
        node_id="T1",
        verification_type=VerificationType.TEST_COMMAND,
        target_path=name,
        expected_pattern="true",
    )
    claims.nodes.add_verification(row)
    return row


def verify(root: Path) -> None:
    res = runner.invoke(app, ["verify", "run", "T1", "--ref", "origin/main", "-C", str(root)])
    assert res.exit_code in (0, 1), res.output


def listed(root: Path) -> list[dict[str, Any]]:
    res = runner.invoke(app, ["verify", "list", "T1", "--json", "-C", str(root)])
    assert res.exit_code == 0, res.output
    rows: list[dict[str, Any]] = json.loads(res.stdout)
    return rows


def test_a_row_stores_the_start_and_seconds_it_ran_for(tmp_path: Path, clock: FakeClock) -> None:
    claims, root = estate(tmp_path)
    command(claims, "first")

    verify(root)

    [stored] = NodeRepository(
        closed_with_test(DatabaseManager(root / ".taskmanager"))
    ).get_verification_results("T1")
    assert stored.seconds == ROW_SECONDS
    assert stored.started_at == datetime(2030, 1, 1, tzinfo=UTC)


def test_verify_list_and_task_get_show_the_rows_start_and_seconds(
    tmp_path: Path, clock: FakeClock
) -> None:
    claims, root = estate(tmp_path)
    command(claims, "first")

    verify(root)

    [row] = listed(root)
    assert (row["last"]["started_at"], row["last"]["seconds"]) == (START, ROW_SECONDS)
    res = runner.invoke(app, ["task", "get", "T1", "--json", "-C", str(root)])
    assert res.exit_code == 0, res.output
    [verification] = json.loads(res.stdout)["verifications"]
    assert (verification["last"]["started_at"], verification["last"]["seconds"]) == (
        START,
        ROW_SECONDS,
    )


def test_a_row_the_budget_never_started_holds_neither_start_nor_seconds(
    tmp_path: Path, clock: FakeClock
) -> None:
    claims, root = estate(
        tmp_path, gated("api").model_copy(update={"verify_jobs": 1, "verify_budget": 2})
    )
    command(claims, "first")
    command(claims, "second")

    verify(root)

    ran, skipped = listed(root)
    assert (ran["last"]["started_at"], ran["last"]["seconds"]) == (START, ROW_SECONDS)
    assert skipped["last"]["timed_out"] is True
    assert (skipped["last"]["started_at"], skipped["last"]["seconds"]) == (None, None)
