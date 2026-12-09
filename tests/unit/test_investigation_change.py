"""An investigation closes only after a change its node's resumed step reads, or hands the node to
its owner naming why nothing changed; the owner's failed decision reopens through `reopen`, and
through `investigate` on a decision raised before that key."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from integration.flow_estate import copied, quick_tm  # noqa: F401
from support.owned import owned_args
from support.schemas import (
    before_schema_19,
    before_schema_20,
    before_schema_21,
    before_schema_24,
    before_schema_25,
)
from typer.testing import CliRunner

from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.core.status import DecisionEffect
from taskmanager.engine.decisions.failed import last_failed_decision
from taskmanager.engine.decisions.model import DecisionOption

runner = CliRunner()
SPEC = "S1"
PLAN = "S1-P1"
NODE = f"{PLAN}-t"
OTHER = f"{PLAN}-o"
CAUSE = "the runner the gate needs is down, and no brief change brings it back"
REFUSED = f"nothing {NODE}'s resumed step reads changed since the claim"
REOPEN_LABEL = (
    "Reopen: back to the work, review, landing and failed-step counts cleared, the "
    "investigation count kept"
)


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, (args, res.output)
    return res


def refused(root: Path, *args: str) -> str:
    res = tm(root, *args)
    assert res.exit_code != 0, (args, res.output)
    return " ".join(res.output.split())


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", SPEC, "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", SPEC, "--slug", "P1")
    for slug in ("t", "o"):
        ok(
            root,
            *("task", "add", slug, "--plan", PLAN, "--slug", slug, "--repo", "core"),
            *("--set", f'declared_files=["{slug}.py"]', "--no-review", "--no-fix"),
        )
    ok(root, "config", "set", "max_step_failures", "1")


@pytest.fixture(name="root")
def root_fixture(tmp_path: Path) -> Path:
    return copied("investigation-change", build, tmp_path / "estate")


def task(root: Path, node: str = NODE) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(ok(root, "task", "get", node, "--json").stdout)
    return doc


def start(root: Path, node: str = NODE) -> dict[str, Any]:
    res = ok(root, "task", "start", node, "--agent", "agent-a", "--session", "sess-1")
    step: dict[str, Any] = yaml.safe_load(res.stdout)
    return step


def investigating(root: Path) -> None:
    """`NODE` failed once with a resume point, and its investigation claimed."""
    assert start(root)["action"] == "implement"
    ok(root, "task", "release", NODE)
    assert task(root)["status"] == "FAILED"
    assert start(root)["action"] == "investigate"


def failed_decisions(root: Path) -> list[dict[str, Any]]:
    listed = json.loads(ok(root, "decision", "list", "--status", "open", "--json").stdout)
    return [d for d in listed if d["title"] == f"{NODE} failed: abandon, or reopen?"]


def test_an_investigation_that_changed_nothing_its_step_reads_is_refused_its_close(
    root: Path,
) -> None:
    investigating(root)
    ok(root, "note", "add", NODE, "the gate needs a fixture")

    said = refused(root, "task", "complete", NODE)

    assert REFUSED in said
    assert '--unchanged "<cause>"' in said
    doc = task(root)
    assert (doc["status"], doc["lease"]["action"]) == ("INVESTIGATING", "investigate")


CHANGES: dict[str, tuple[str, ...]] = {
    "section": ("section", "set", f"{NODE}:acceptance", "--content", "the fixture is named"),
    "verification": ("verify", "add", NODE, "-t", "file_exists", "--target", "t.py"),
    "models": ("task", "update", NODE, "--models", "strong"),
    "edge": ("task", "depends", NODE, "--add", OTHER),
    "condition": ("task", "condition", "add", NODE, "--needs", "a runner", "--command", "true"),
    "sibling": ("task", "add", "n", "--plan", PLAN, "--slug", "n", "--repo", "core"),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_an_investigation_closes_once_one_thing_its_step_reads_changed(
    root: Path, change: str
) -> None:
    investigating(root)

    ok(root, *CHANGES[change])
    ok(root, "task", "complete", NODE)

    doc = task(root)
    assert (doc["status"], doc["lease"], doc["investigations"]) == ("READY", None, 1)


def test_a_split_closes_the_investigation_without_another_change(root: Path) -> None:
    investigating(root)
    lease = _claims(root).runtime.get_lease(NODE)
    assert lease is not None and lease.investigate_hash is not None

    ok(root, "task", "complete", NODE, "--superseded-by", OTHER)

    assert task(root)["status"] == "SUPERSEDED"


def test_unchanged_spends_the_investigation_and_opens_the_failed_decision_quoting_the_cause(
    root: Path,
) -> None:
    investigating(root)

    ok(root, "task", "complete", NODE, "--unchanged", f"  {CAUSE} ")

    doc = task(root)
    assert (doc["status"], doc["resume_at"], doc["lease"], doc["investigations"]) == (
        "FAILED",
        None,
        None,
        1,
    )
    (decision,) = failed_decisions(root)
    context = ok(root, "section", "get", f"{decision['id']}:context").stdout
    assert f"its investigation changed nothing its step reads: {CAUSE}" in context
    shown = ok(root, "decision", "get", decision["id"], "--json").stdout
    options = json.loads(shown)["decision"]["options"]
    assert [(o["key"], o["label"], o["effect"]) for o in options] == [
        ("abandon", "Abandon it", "abandon"),
        ("reopen", REOPEN_LABEL, "reopen"),
    ]


def test_unchanged_is_refused_once_something_the_step_reads_changed(root: Path) -> None:
    investigating(root)
    ok(root, *CHANGES["models"])

    said = refused(root, "task", "complete", NODE, "--unchanged", CAUSE)

    assert f"--unchanged says nothing changed, but what {NODE}'s resumed step reads" in said
    assert task(root)["status"] == "INVESTIGATING"


@pytest.mark.parametrize(
    ("flags", "message"),
    [
        (("--unchanged", "  "), "--unchanged names the cause"),
        (("--unchanged", CAUSE, "--superseded-by", OTHER), "pass one"),
    ],
)
def test_unchanged_needs_a_cause_and_no_split(
    root: Path, flags: tuple[str, ...], message: str
) -> None:
    investigating(root)

    assert message in refused(root, "task", "complete", NODE, *flags)
    assert task(root)["status"] == "INVESTIGATING"


def test_unchanged_closes_an_investigation_only(root: Path) -> None:
    assert start(root)["action"] == "implement"

    said = refused(root, "task", "complete", NODE, "--unchanged", CAUSE)

    assert "--unchanged closes an investigation only" in said
    assert task(root)["status"] == "IMPLEMENTING"


def test_the_owners_reopen_clears_the_counts_and_keeps_the_investigation(root: Path) -> None:
    investigating(root)
    ok(root, "task", "complete", NODE, "--unchanged", CAUSE)
    (decision,) = failed_decisions(root)

    ok(root, "decision", "answer", decision["id"], "--option", "reopen")

    doc = task(root)
    assert (doc["status"], doc["step_failures"], doc["investigations"]) == ("READY", 0, 1)


def test_the_migration_rekeys_a_stored_investigate_option_and_the_reopen_works(
    root: Path,
) -> None:
    investigating(root)
    ok(root, "task", "complete", NODE, "--unchanged", CAUSE)
    (current,) = failed_decisions(root)
    ok(root, "decision", "withdraw", current["id"])
    claims = _claims(root)
    old = claims.ops.add_decision(
        f"{NODE} failed: abandon, or investigate?",
        options=[
            DecisionOption(key="abandon", label="Abandon it", effect=DecisionEffect.ABANDON),
            DecisionOption(
                key="investigate",
                label="Investigate and reopen it",
                effect=DecisionEffect.REOPEN,
            ),
        ],
        raised_by=NODE,
        blocks=[NODE],
        subject=NODE,
        custom_effect=DecisionEffect.REOPEN,
    )
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        before_schema_25(conn)
        before_schema_24(conn)
        conn.execute("PRAGMA user_version = 22")
        conn.commit()

    ok(root, "db", "migrate")

    found = last_failed_decision(_claims(root).ops, NODE)
    assert found is not None and found.id == old
    assert [o["key"] for o in found.frontmatter["decision"]["options"]] == ["abandon", "reopen"]
    ok(root, "decision", "answer", old, "--option", "reopen")

    doc = task(root)
    assert (doc["status"], doc["step_failures"], doc["investigations"]) == ("READY", 0, 1)


def test_an_investigation_claimed_before_the_lease_held_its_hash_closes_after_tm_db_migrate(
    root: Path,
) -> None:
    investigating(root)
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        before_schema_19(conn)
        conn.execute("PRAGMA user_version = 18")
        conn.commit()

    ok(root, "db", "migrate")

    lease = _claims(root).runtime.get_lease(NODE)
    assert lease is not None and lease.investigate_hash is None
    ok(root, "task", "complete", NODE)
    assert task(root)["status"] == "READY"
