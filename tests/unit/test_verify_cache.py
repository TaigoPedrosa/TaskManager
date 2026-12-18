import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from lifecycle_estate import add, branch_at, gated, make_estate
from support.closing import closed_with_test
from support.repos import copy_repo, git
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import LedgerEvent, Node, NodeVerification
from taskmanager.core.status import Merge
from taskmanager.db.cache_repo import CacheRepository
from taskmanager.db.connection import DatabaseManager
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine import git as gitops
from taskmanager.engine.verification import VerificationResult, result_line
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


def seconds(output: str) -> str:
    found = re.search(
        r"^PASS test_command counted \((?:cached, )?(\d+\.\d) s\): ", output, re.MULTILINE
    )
    assert found, output
    return found.group(1)


def test_a_pass_is_served_at_another_commit_with_the_same_tree(counted: Path) -> None:
    core = counted / "core"
    first = verify(counted, "HEAD")
    tree = git(core, "rev-parse", "HEAD^{tree}")
    squash = gitops.commit_tree(core, tree, git(core, "rev-parse", "HEAD"), "squash")

    after = verify(counted, squash)

    assert re.search(r"^PASS test_command counted \(cached, ", after, re.MULTILINE)
    assert seconds(after) == seconds(first)
    assert runs(counted) == 1


def test_a_row_runs_again_at_a_commit_with_another_tree(counted: Path) -> None:
    core = counted / "core"
    verify(counted, "HEAD")
    (core / "other.txt").write_text("other\n")
    git(core, "add", "other.txt")
    git(core, "commit", "-q", "-m", "other")

    after = verify(counted, "HEAD")

    assert "cached, " not in after
    assert runs(counted) == 2


def test_a_cache_error_is_printed_and_the_row_runs(
    counted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def locked(*_: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(CacheRepository, "get_verify_pass", locked)
    monkeypatch.setattr(CacheRepository, "put_verify_pass", locked)

    first = runner.invoke(app, ["verify", "run", "T", "--ref", "HEAD", "-C", str(counted)])
    second = runner.invoke(app, ["verify", "run", "T", "--ref", "HEAD", "-C", str(counted)])

    assert first.exit_code == 0, first.output
    assert re.search(r"^PASS test_command counted \(\d+\.\d s\): ", second.stdout, re.MULTILINE)
    assert runs(counted) == 2
    lines = first.stderr.splitlines()
    assert len(lines) == 2, first.stderr
    read, write = lines
    assert "test_command counted" in read and "database is locked" in read
    assert "test_command counted" in write and "database is locked" in write
    assert read != write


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


def twin_tasks(tmp_path: Path, command: str) -> Path:
    """A plan `P` whose tasks `P-a` and `P-b` each hold the same `test_command` row on `api`;
    returns the estate."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "P", NodeKind.PLAN)
    for task in ("P-a", "P-b"):
        add(claims, task, parent="P", merge=Merge.PARENT, checks=False)
        claims.nodes.add_verification(
            NodeVerification(
                node_id=task,
                verification_type=VerificationType.TEST_COMMAND,
                target_path="counted",
                expected_pattern=command,
            )
        )
        branch_at(tmp_path / "estate" / "api", f"tm/{task}")
    return tmp_path / "estate"


def verify_plan(estate: Path) -> str:
    done = runner.invoke(app, ["verify", "run", "P", "-C", str(estate)])
    return done.output


def test_identical_rows_in_one_run_run_once_and_the_second_reports_shared(
    tmp_path: Path,
) -> None:
    estate = twin_tasks(tmp_path, "echo ran >> counter")

    out = verify_plan(estate)

    assert runs(estate) == 1
    assert len(re.findall(r"^PASS test_command counted \(\d+\.\d s\): ", out, re.MULTILINE)) == 1
    assert (
        len(re.findall(r"^PASS test_command counted \(shared with #\d+, ", out, re.MULTILINE)) == 1
    )
    assert "(cached, " not in out
    assert out.rstrip().endswith("0 cached, 1 shared")


def test_a_row_folded_into_a_failed_row_fails_with_it(tmp_path: Path) -> None:
    estate = twin_tasks(tmp_path, "echo ran >> counter; exit 1")

    out = verify_plan(estate)

    assert runs(estate) == 1
    assert len(re.findall(r"^FAIL test_command counted \(", out, re.MULTILINE)) == 2
    assert (
        len(re.findall(r"^FAIL test_command counted \(shared with #\d+, ", out, re.MULTILINE)) == 1
    )


def test_a_shared_result_line_names_the_row_it_shared() -> None:
    result = VerificationResult(
        9, "counted", VerificationType.TEST_COMMAND, True, "ok", seconds=4.2, shared=7
    )

    assert result_line(result) == "PASS test_command counted (shared with #7, 4.2 s): ok"
    assert "shared" not in result_line(
        VerificationResult(9, "counted", VerificationType.TEST_COMMAND, True, "ok", seconds=4.2)
    )


def test_a_verification_run_with_shared_rows_names_them_in_the_events_tab(
    tmp_path: Path,
) -> None:
    estate = twin_tasks(tmp_path, "echo ran >> counter")
    verify_plan(estate)

    (event,) = events(estate)

    assert re.fullmatch(r"2 checks, 0 cached, 1 shared, \d+(\.\d)? s\.", event["body"][0])
    plain = LedgerEvent(
        actor_id="cli",
        command="verification_run",
        target_id="P",
        payload={"passed": True, "count": 3, "cached": 0},
    )
    assert "shared" not in event_view(Row("h", plain), {})["body"][0]


def test_a_container_run_reports_the_wall_time_not_the_rows_summed_seconds(
    tmp_path: Path,
) -> None:
    estate = twin_tasks(tmp_path, "sleep 1.5; echo ran >> counter")

    first = verify_plan(estate)
    second = verify_plan(estate)

    assert "1 shared" in first and "(cached, " in second
    wall, again = (event["body"][0] for event in events(estate))
    assert float(re.search(r", (\d+(?:\.\d)?) s\.", wall).group(1)) < 2.9
    assert float(re.search(r", (\d+(?:\.\d)?) s\.", again).group(1)) < 1.0
    assert all(float(s) < 1.0 for s in re.findall(r"rows in (\d+\.\d) s", second))
