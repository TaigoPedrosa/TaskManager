"""`tm section append` adds one entry without racing tm's own entries in the section, and a
landing or sync agent leaves a note under its lease."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lifecycle_estate import (
    add,
    gated,
    make_estate,
    section,
    unsynced,  # noqa: F401
)
from support.owned import tok
from typer.testing import CliRunner

from taskmanager.cli.main import app as cli_app
from taskmanager.core.enums import LedgerCommand
from taskmanager.core.status import Action, Outcome, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")


def estate(tmp_path: Path) -> Claims:
    claims = make_estate(tmp_path, repos=(), config=gated("api"))
    add(claims, "T1")
    return claims


def tm(claims: Claims, *argv: str) -> object:
    return CliRunner().invoke(cli_app, [*argv, "-C", str(claims.root)])


def test_an_appended_entry_is_stamped_and_sits_beside_tms_own_entry(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    claims.note("T1", "merge", "landed on main")
    entry = tmp_path / "entry.txt"
    entry.write_text("keep the lockfile from the branch\n")

    result = tm(claims, "section", "append", "T1:merge", "--file", str(entry))

    assert result.exit_code == 0, result.output
    first, second = section(claims, "T1", "merge").split("\n\n")
    assert first.endswith(" landed on main")
    assert second[16:] == " keep the lockfile from the branch"
    claims.note("T1", "merge", "verified")
    assert section(claims, "T1", "merge").count("\n\n") == 2


def test_an_entry_is_the_text_of_the_argument_or_the_content_option(tmp_path: Path) -> None:
    claims = estate(tmp_path)

    assert tm(claims, "section", "append", "T1:merge", "from the argument").exit_code == 0
    assert (
        tm(claims, "section", "append", "T1:merge", "--content", "from the option").exit_code == 0
    )

    entries = section(claims, "T1", "merge").split("\n\n")
    assert [e[16:] for e in entries] == [" from the argument", " from the option"]


def test_an_entry_keeps_the_header_the_section_already_has(tmp_path: Path) -> None:
    claims = estate(tmp_path)
    tm(claims, "section", "set", "T1:merge", "first", "--header", "## Landing")

    tm(claims, "section", "append", "T1:merge", "second")

    stored = claims.nodes.get_section("T1", "merge")
    assert stored is not None and stored.header == "## Landing"
    assert stored.content.startswith("first\n\n")


def test_an_append_without_a_key_or_text_is_refused_and_writes_nothing(tmp_path: Path) -> None:
    claims = estate(tmp_path)

    assert tm(claims, "section", "append", "T1", "text").exit_code == 1
    assert tm(claims, "section", "append", "T1:merge").exit_code == 1
    assert tm(claims, "section", "append", "T1:merge", "  ").exit_code == 1
    assert claims.nodes.get_section("T1", "merge") is None


def test_an_append_to_a_missing_node_is_refused(tmp_path: Path) -> None:
    claims = estate(tmp_path)

    result = tm(claims, "section", "append", "NOPE:merge", "text")

    assert result.exit_code != 0
    assert claims.nodes.get_section("NOPE", "merge") is None
    with pytest.raises(OperationError, match="No node 'NOPE'"):
        claims.ops.append_entry("NOPE", "merge", "text")


def test_the_read_and_the_write_of_an_append_share_one_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = estate(tmp_path)
    locked: list[bool] = []
    read = claims.nodes.get_section

    def watching(node_id: str, key: str):
        with claims.nodes.db.get_state_connection() as conn:
            locked.append(conn.in_transaction)
        return read(node_id, key)

    monkeypatch.setattr(claims.nodes, "get_section", watching)
    claims.ops.append_entry("T1", "merge", "one")

    assert locked == [True]


def test_an_append_is_one_ledger_entry_of_its_own(tmp_path: Path) -> None:
    claims = estate(tmp_path)

    claims.ops.append_entry("T1", "merge", "one")

    events = claims.ops.ledger_repo.list_events(target_id="T1:merge")
    assert [e.command for e in events] == [LedgerCommand.SECTION_APPEND]


def landing(tmp_path: Path, action: Action) -> Claims:
    claims = estate(tmp_path)
    claims.nodes.save_node(
        claims.node("T1").model_copy(update={"outcome": Outcome.APPROVE, "status": Status.REVIEWED})
    )
    if action == Action.SYNC:
        assert claims.hold_for_sync("T1")
    else:
        claims.landing = _NoLanding()
        claims.start("T1", "merger", "s1")
    return claims


class _NoLanding:
    def start_merge(self, node_id: str) -> str:
        return "job-1"


@pytest.mark.parametrize("action", [Action.MERGE, Action.SYNC])
def test_a_note_is_recorded_under_a_merge_or_sync_lease(tmp_path: Path, action: Action) -> None:
    claims = landing(tmp_path, action)
    holder = "merger" if action == Action.MERGE else "tm"

    added = claims.add_note(
        "T1", "kept theirs on the lockfile", agent=holder, token=tok(claims, "T1")
    )

    assert (added.number, added.text) == (1, "kept theirs on the lockfile")


@pytest.mark.parametrize("action", [Action.MERGE, Action.SYNC])
def test_a_note_under_a_merge_or_sync_lease_names_the_holder(
    tmp_path: Path, action: Action
) -> None:
    claims = landing(tmp_path, action)

    with pytest.raises(OperationError, match="holds no live lease"):
        claims.add_note("T1", "x", agent="intruder", token=tok(claims, "T1"))
    assert claims.nodes.get_notes("T1") == []


@pytest.mark.parametrize("action", [Action.MERGE, Action.SYNC])
def test_an_append_under_a_merge_or_sync_lease_takes_the_agent_and_token(
    tmp_path: Path, action: Action
) -> None:
    claims = landing(tmp_path, action)
    holder = "merger" if action == Action.MERGE else "tm"
    token = tok(claims, "T1")

    refused = tm(
        claims, "section", "append", "T1:merge", "x", "--agent", "intruder", "--token", token
    )
    assert refused.exit_code == 1 and "that claim's --token" in refused.output
    unnamed = tm(claims, "section", "append", "T1:merge", "x")
    assert unnamed.exit_code == 1
    assert claims.nodes.get_section("T1", "merge") is None

    ok = tm(
        claims, "section", "append", "T1:merge", "kept theirs", "--agent", holder, "--token", token
    )
    assert ok.exit_code == 0, ok.output
    assert section(claims, "T1", "merge").endswith(" kept theirs")


def test_a_sync_agents_append_to_the_claimed_nodes_merge_renews_the_sync_lease(
    tmp_path: Path,
) -> None:
    claims = landing(tmp_path, Action.SYNC)
    stale = datetime.now(tz=UTC) - timedelta(seconds=600)
    with closing(sqlite3.connect(claims.root / ".taskmanager" / "state.db")) as db, db:
        db.execute(
            "UPDATE leases SET last_heartbeat = ? WHERE task_id = 'T1'", (stale.isoformat(),)
        )
    token = tok(claims, "T1")

    ok = tm(
        claims, "section", "append", "T1:merge", "kept theirs", "--agent", "tm", "--token", token
    )

    assert ok.exit_code == 0, ok.output
    lease = claims.runtime.get_lease("T1")
    assert lease is not None and lease.last_heartbeat > stale
