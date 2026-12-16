import re
from pathlib import Path
from typing import Any

import pytest
from support.closing import closed_with_test
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import LedgerEvent, Node, NodeVerification
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import git as gitops
from taskmanager.web.events import Row, event_view

runner = CliRunner()


@pytest.fixture
def counted(estate: Path, tmp_path: Path) -> Path:
    """A task whose one row appends a line to `counter` in the estate and passes, on the clone
    `core`."""
    copy_repo(tmp_path / "origins" / "core.git", estate / "core")
    db = closed_with_test(DatabaseManager(estate / ".taskmanager"))
    nodes = NodeRepository(db)
    nodes.save_node(Node(id="T", kind=NodeKind.TASK, title="T", target_repo="core"))
    nodes.add_verification(
        NodeVerification(
            node_id="T",
            verification_type=VerificationType.TEST_COMMAND,
            target_path="counted",
            expected_pattern="echo ran >> counter",
        )
    )
    return estate


def verify(estate: Path, ref: str) -> str:
    done = runner.invoke(app, ["verify", "run", "T", "--ref", ref, "-C", str(estate)])
    assert done.exit_code == 0, done.output
    return done.output


def runs(estate: Path) -> int:
    return len((estate / "counter").read_text().splitlines())


def events(estate: Path) -> list[dict[str, Any]]:
    ledger = LedgerRepository(closed_with_test(DatabaseManager(estate / ".taskmanager")))
    return [event_view(Row("h", e), {}) for e in ledger.after(0) if e.command == "verification_run"]


def test_a_row_that_passed_on_a_commit_is_reported_cached_and_not_run_again(counted: Path) -> None:
    first = verify(counted, "HEAD")
    second = verify(counted, "HEAD")

    assert re.search(r"^PASS test_command counted \(\d+\.\d s\): ", first, re.MULTILINE)
    assert "ran 1 rows in" in first
    assert first.rstrip().endswith("0 cached")
    assert re.search(r"^PASS test_command counted \(cached, \d+\.\d s\): ", second, re.MULTILINE)
    assert second.rstrip().endswith("1 cached")
    assert runs(counted) == 1


def test_a_squash_commit_holding_the_same_tree_runs_the_row_again(counted: Path) -> None:
    core = counted / "core"
    verify(counted, "HEAD")
    tree = git(core, "rev-parse", "HEAD^{tree}")
    squash = gitops.commit_tree(core, tree, git(core, "rev-parse", "HEAD"), "squash")

    after = verify(counted, squash)

    assert "cached, " not in after
    assert runs(counted) == 2


def test_the_events_view_words_the_cached_count_and_a_row_without_it_reads_the_plain_count(
    counted: Path,
) -> None:
    verify(counted, "HEAD")
    verify(counted, "HEAD")

    first, second = events(counted)

    assert first["body"][0].startswith("1 checks, 0 cached, ")
    assert re.fullmatch(r"1 checks, 1 cached, \d+(\.\d)? s\.", second["body"][0])
    plain = LedgerEvent(
        actor_id="cli",
        command="verification_run",
        target_id="T",
        payload={"passed": True, "count": 3},
    )
    assert event_view(Row("h", plain), {})["body"] == ["3 checks."]
