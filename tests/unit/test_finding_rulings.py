"""A decision names the findings it rules on, and its answer rules them: `dismissed` closes a
finding, `minor` makes it minor, `upheld` keeps it open and blocking. A later review neither files
at a ruled finding's location nor reopens it, a fix does not dispute it again, and every reader of
a finding carries its ruling."""

import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import Result
from fastapi.testclient import TestClient
from integration.flow_estate import based, copied, quick_tm  # noqa: F401
from pydantic import ValidationError
from support.owned import owned_args
from support.schemas import (
    before_schema_20,
    before_schema_21,
    before_schema_24,
    before_schema_25,
)
from typer.testing import CliRunner

from taskmanager.cli.common import _claims
from taskmanager.cli.main import app
from taskmanager.core.models import Finding
from taskmanager.core.status import Ruling, Severity
from taskmanager.db.schema import STATE_SCHEMA_SQL, STATE_SCHEMA_VERSION
from taskmanager.web.app import create_app

TASK = "S1-P1-a"
OTHER = "S1-P1-b"
AT = "core/a.py:read"
runner = CliRunner()


def tm(root: Path, *args: str) -> Result:
    return runner.invoke(app, [*owned_args(root, args), "-C", str(root)])


def ok(root: Path, *args: str) -> Result:
    res = tm(root, *args)
    assert res.exit_code == 0, res.output
    return res


def refused(root: Path, *args: str) -> str:
    res = tm(root, *args)
    assert res.exit_code != 0, res.output
    return " ".join(res.output.split())


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def claim(root: Path, agent: str, node: str = TASK) -> dict[str, Any]:
    step: dict[str, Any] = yaml.safe_load(
        ok(root, "task", "start", node, "--agent", agent, "--session", "s").stdout
    )
    return step


def committed(root: Path, worktree: Path, name: str) -> str:
    (worktree / name).write_text(f"{name}\n")
    git(worktree, "add", name)
    git(worktree, "commit", "-q", "-m", f"change {name}")
    ok(root, "task", "update", TASK, "--set", 'declared_files=["a.py", "b.py", "c.py"]')
    return git(worktree, "rev-parse", "HEAD")


def build(root: Path) -> None:
    ok(root, "spec", "add", "S", "--slug", "S1", "--no-review", "--no-fix")
    ok(root, "plan", "add", "P", "--spec", "S1", "--slug", "P1")
    for slug in ("a", "b"):
        ok(root, "task", "add", slug, "--plan", "S1-P1", "--slug", slug)
        ok(root, "task", "update", f"S1-P1-{slug}", "--repo", "core")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """`TASK` implemented, then rejected by a review raising two blocking findings, and a
    finding-free `OTHER`. The steps run in the copy: a worktree cut in the shared estate would
    sit outside it."""
    root = copied("finding-rulings", build, tmp_path / "estate")
    step = claim(root, "impl")
    committed(root, Path(step["worktree"]), "a.py")
    ok(root, "task", "complete", TASK)
    assert claim(root, "rev-1")["action"] == "review"
    ok(root, "finding", "add", TASK, "--at", AT, "--breaks", "drops a row", "--blocking")
    ok(root, "finding", "add", TASK, "--at", "core/a.py:sum", "--breaks", "overflows", "--blocking")
    ok(root, "task", "review", TASK, "--reject")
    return root


def listed(root: Path, node: str = TASK) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = yaml.safe_load(ok(root, "finding", "list", node, "--yaml").stdout)
    return rows


def ruling_of(root: Path, number: int = 1) -> tuple[str, str, str | None, str | None]:
    [f] = [f for f in listed(root) if f["number"] == number]
    return f["state"], f["severity"], f["ruling"], f["ruled_by"]


def raise_ruling(root: Path, *extra: str, findings: str = f"{TASK}#1") -> str:
    out = ok(
        root,
        "decision",
        "add",
        "Does the dropped row stand?",
        "--findings",
        findings,
        "--option",
        "keep|It stands|the row is dropped||upheld",
        "--option",
        "drop|It does not|the row is never read|none|dismissed",
        "--option",
        "later|Fix it after|the row matters later||minor",
        "--option",
        "ask|Ask again",
        *extra,
    ).stdout
    return out.split("Raised decision ")[1].split()[0]


def disputed(root: Path) -> None:
    """The fix disputes finding 1, fixes finding 2 and closes, which sends `TASK` to its
    re-review."""
    step = claim(root, "fix-1")
    assert step["action"] == "fix"
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "the row is never read")
    fixed = committed(root, Path(step["worktree"]), "b.py")
    ok(root, "finding", "close", TASK, "2", "--commit", fixed)
    ok(root, "task", "complete", TASK)


def test_a_dismissed_ruling_closes_its_finding_and_the_re_review_cannot_reopen_or_refile_it(
    root: Path,
) -> None:
    disputed(root)
    decision = raise_ruling(root)

    ok(root, "decision", "answer", decision, "--option", "drop")

    assert ruling_of(root) == ("closed", "blocking", "dismissed", decision)
    assert ruling_of(root, 2) == ("closed", "blocking", None, None)
    review = claim(root, "rev-2")
    assert review["action"] == "review"
    assert review["ruled"] == [{"number": 1, "ruling": "dismissed", "ruled_by": decision}]
    assert review["answered_since_verdict"] == [2]
    said = refused(root, "finding", "reopen", TASK, "1")
    assert f"{TASK} #1 was ruled dismissed by {decision}" in said
    assert "it stays as ruled" in said
    said = refused(
        root, "finding", "add", TASK, "--at", f" {AT.upper()} ", "--breaks", "x", "--minor"
    )
    assert f"{TASK} #1 was ruled dismissed by {decision}" in said
    assert f"no review files at {AT} again" in said
    assert ruling_of(root) == ("closed", "blocking", "dismissed", decision)
    ok(root, "finding", "reopen", TASK, "2")
    ok(root, "finding", "add", TASK, "--at", "core/b.py:x", "--breaks", "y", "--minor")


def test_a_minor_ruling_makes_the_finding_minor_and_leaves_its_state(root: Path) -> None:
    disputed(root)
    decision = raise_ruling(root)

    ok(root, "decision", "answer", decision, "--option", "later")

    assert ruling_of(root) == ("disputed", "minor", "minor", decision)


def test_an_upheld_ruling_opens_a_disputed_finding_and_the_re_review_rejects_on_it(
    root: Path,
) -> None:
    disputed(root)
    decision = raise_ruling(root)

    ok(root, "decision", "answer", decision, "--option", "keep")

    assert ruling_of(root) == ("open", "blocking", "upheld", decision)
    review = claim(root, "rev-2")
    assert review["ruled"] == [{"number": 1, "ruling": "upheld", "ruled_by": decision}]
    assert review["answered_since_verdict"] == [2]
    # Nothing new is found, and the upheld finding still holds the landing.
    ok(root, "task", "review", TASK, "--clean")
    assert (
        yaml.safe_load(ok(root, "task", "get", TASK, "--yaml").stdout)["verdict"]
        == "1 blocking open"
    )


def test_a_fix_closes_an_upheld_finding_with_its_commit_and_never_disputes_it(root: Path) -> None:
    worktree = Path(claim(root, "fix-1")["worktree"])
    decision = raise_ruling(root)
    ok(root, "decision", "answer", decision, "--option", "keep")

    said = refused(root, "finding", "dispute", TASK, "1", "--evidence", "never read")

    assert f"{TASK} #1 was ruled upheld by {decision}: the owner's ruling stands" in said
    assert "it is not disputed again" in said
    assert "has no finding 9" in refused(root, "finding", "dispute", TASK, "9", "--evidence", "e")
    ok(root, "finding", "dispute", TASK, "2", "--evidence", "the sum is bounded")
    fixed = committed(root, worktree, "c.py")
    ok(root, "finding", "close", TASK, "1", "--commit", fixed)
    assert ruling_of(root) == ("closed", "blocking", "upheld", decision)


def test_a_custom_answer_or_an_option_with_no_ruling_rules_nothing(root: Path) -> None:
    first = raise_ruling(root)
    second = raise_ruling(root)

    ok(root, "decision", "answer", first, "--custom", "talk it over")
    ok(root, "decision", "answer", second, "--option", "ask")

    assert ruling_of(root) == ("open", "blocking", None, None)


def test_a_finding_is_ruled_once_and_a_reopened_decision_lifts_its_ruling(root: Path) -> None:
    first = raise_ruling(root)
    second = raise_ruling(root, findings=f"{TASK}#1,{TASK}#2")
    ok(root, "decision", "answer", first, "--option", "drop")

    said = refused(root, "decision", "answer", second, "--option", "keep")
    assert f"{TASK}#1 is already ruled dismissed by {first}" in said
    assert "reopen that decision to rule it again" in said
    assert ruling_of(root, 2) == ("open", "blocking", None, None)
    said = refused(
        root, "decision", "add", "Again?", "--findings", f"{TASK}#1", "--option", "a|A|||minor"
    )
    assert f"{TASK}#1 is already ruled dismissed by {first}" in said

    ok(root, "decision", "reopen", first)

    assert ruling_of(root) == ("closed", "blocking", None, None)
    ok(root, "decision", "answer", second, "--option", "keep")
    assert ruling_of(root) == ("open", "blocking", "upheld", second)
    assert ruling_of(root, 2) == ("open", "blocking", "upheld", second)
    ok(root, "decision", "reopen", second)
    ok(root, "decision", "answer", second, "--custom", "leave it")
    ok(root, "decision", "reopen", second)
    assert [f["ruling"] for f in listed(root)] == [None, None]


def test_the_ledger_records_each_ruling_and_each_lifting_on_the_findings_node(
    root: Path,
) -> None:
    decision = raise_ruling(root)
    ok(root, "decision", "answer", decision, "--option", "drop")
    ok(root, "decision", "reopen", decision)

    events = _claims(root).ops.ledger_repo.events_of([TASK])[TASK]

    assert [e.payload for e in events if e.command == "finding ruled"] == [
        {"number": 1, "ruling": "dismissed", "decision": decision},
        {"number": 1, "ruling": None, "decision": decision},
    ]


@pytest.mark.parametrize(
    ("args", "says"),
    [
        (
            ("--option", "a|A|||upheld"),
            "an option's ruling needs --findings naming what it rules on",
        ),
        (
            ("--findings", f"{TASK}#1", "--option", "a|A"),
            "--findings names what an option's ruling rules on",
        ),
        (("--findings", f"{TASK}", "--option", "a|A|||minor"), f"'{TASK}' names no finding"),
        (("--findings", f"{TASK}#0", "--option", "a|A|||minor"), f"'{TASK}#0' names no finding"),
        (("--findings", f"{TASK}#9", "--option", "a|A|||minor"), f"{TASK} has no finding 9"),
        (("--findings", f"{OTHER}#1", "--option", "a|A|||minor"), f"{OTHER} has no finding 1"),
        (
            ("--findings", f"{TASK}#1", "--option", "a|A|||void"),
            "'void' is not a ruling (rulings: upheld, dismissed, minor)",
        ),
        (
            ("--findings", f"{TASK}#1", "--option", "a|A|||minor|x"),
            "--option takes 'key|Label|description|effect|ruling'",
        ),
    ],
)
def test_a_decision_that_names_its_findings_wrongly_is_refused_and_writes_nothing(
    root: Path, args: tuple[str, ...], says: str
) -> None:
    said = refused(root, "decision", "add", "Rule?", *args)

    assert says in said
    assert yaml.safe_load(ok(root, "decision", "list", "--yaml").stdout) == []


def test_a_finding_named_twice_is_ruled_once_and_tm_decision_get_names_each_ruling(
    root: Path,
) -> None:
    decision = raise_ruling(root, findings=f"{TASK}#1, {TASK}#1")

    got = json.loads(ok(root, "decision", "get", decision, "--json").stdout)["decision"]
    assert got["findings"] == [f"{TASK}#1"]
    assert [(o["key"], o["ruling"]) for o in got["options"]] == [
        ("keep", "upheld"),
        ("drop", "dismissed"),
        ("later", "minor"),
        ("ask", None),
    ]
    shown = " ".join(ok(root, "decision", "get", decision).stdout.split())
    assert f"Rules on: {TASK}#1" in shown
    assert "keep: It stands [rules upheld]" in shown
    assert "ask: Ask again" in shown
    assert "Ask again [rules" not in shown
    plain = ok(root, "decision", "add", "Plain?").stdout.split("Raised decision ")[1].split()[0]
    assert "Rules on" not in ok(root, "decision", "get", plain).stdout


def test_an_answer_refused_for_a_finding_gone_since_the_decision_rules_nothing(
    root: Path,
) -> None:
    decision = raise_ruling(root, findings=f"{TASK}#1,{TASK}#2")
    claims = _claims(root)
    [first, _] = claims.nodes.get_findings(TASK)
    claims.nodes.replace_findings(TASK, [first])

    said = refused(root, "decision", "answer", decision, "--option", "drop")

    assert f"'{decision}' rules on {TASK}#2, which is no finding" in said
    assert ruling_of(root) == ("open", "blocking", None, None)
    assert yaml.safe_load(ok(root, "decision", "get", decision, "--yaml").stdout)["status"] == (
        "OPEN"
    )


def test_every_reader_of_a_finding_carries_its_ruling(root: Path) -> None:
    decision = raise_ruling(root)
    ok(root, "decision", "answer", decision, "--option", "later")

    table = " ".join(ok(root, "finding", "list", TASK).stdout.split())
    assert "Ruling" in table
    assert f"minor by {decision}" in table
    got = json.loads(ok(root, "task", "get", TASK, "--json").stdout)
    assert [(f["ruling"], f["ruled_by"]) for f in got["findings"]] == [
        ("minor", decision),
        (None, None),
    ]
    body = TestClient(create_app(root)).get(f"/api/nodes/{TASK}").json()
    assert [(f["ruling"], f["ruled_by"]) for f in body["findings"]] == [
        ("minor", decision),
        (None, None),
    ]


def test_export_and_restore_keep_each_ruling(root: Path, tmp_path: Path) -> None:
    decision = raise_ruling(root)
    ok(root, "decision", "answer", decision, "--option", "drop")
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "S1-P1.json").read_text())
    [task] = [t for t in doc["plans"][0]["tasks"] if t["id"] == TASK]
    assert [(f["ruling"], f["ruled_by"]) for f in task["findings"]] == [
        ("dismissed", decision),
        (None, None),
    ]

    restored = based(tmp_path / "restored")
    ok(restored, "restore", str(dump))

    assert [(f["state"], f["ruling"], f["ruled_by"]) for f in listed(restored)] == [
        ("closed", "dismissed", decision),
        ("open", None, None),
    ]


def test_a_restore_refuses_a_ruling_that_names_no_decision(root: Path, tmp_path: Path) -> None:
    dump = tmp_path / "dump"
    ok(root, "export", str(dump))
    doc = json.loads((dump / "S1-P1.json").read_text())
    [task] = [t for t in doc["plans"][0]["tasks"] if t["id"] == TASK]
    task["findings"][0]["ruling"] = "dismissed"
    (dump / "S1-P1.json").write_text(json.dumps(doc))

    said = refused(based(tmp_path / "restored"), "restore", str(dump))

    assert f"finding on '{TASK}'" in said
    assert "a ruling names the decision that ruled it" in said


@pytest.mark.parametrize(("ruling", "ruled_by"), [(Ruling.MINOR, None), (None, "decision-D1")])
def test_a_finding_holds_a_ruling_and_its_decision_together(
    ruling: Ruling | None, ruled_by: str | None
) -> None:
    with pytest.raises(ValidationError, match="a ruling names the decision that ruled it"):
        Finding(
            node_id=TASK,
            severity=Severity.MINOR,
            at="a",
            breaks="b",
            ruling=ruling,
            ruled_by=ruled_by,
        )


def test_tm_db_migrate_from_schema_19_keeps_a_live_lease_and_rules_no_finding(
    root: Path,
) -> None:
    step = claim(root, "fix-1")
    state_db = root / ".taskmanager" / "state.db"
    with closing(sqlite3.connect(state_db)) as conn:
        before_schema_25(conn)
        before_schema_24(conn)
        before_schema_21(conn)
        before_schema_20(conn)
        conn.execute("PRAGMA user_version = 19")
        conn.commit()
        leases = conn.execute("SELECT * FROM leases").fetchall()

    migrated = " ".join(ok(root, "db", "migrate").stdout.split())

    assert f"from schema 19 to {STATE_SCHEMA_VERSION}" in migrated
    assert f"Kept the lease of {TASK} (fix-1)" in migrated
    schema = "SELECT sql FROM sqlite_master WHERE name = 'node_findings'"
    with closing(sqlite3.connect(":memory:")) as fresh, closing(sqlite3.connect(state_db)) as conn:
        fresh.executescript(STATE_SCHEMA_SQL)
        assert conn.execute("SELECT * FROM leases").fetchall() == [
            (*lease, lease[6]) for lease in leases
        ]
        assert conn.execute(schema).fetchall() == fresh.execute(schema).fetchall()
        assert conn.execute("PRAGMA user_version").fetchone() == (STATE_SCHEMA_VERSION,) == (25,)
    assert [f["ruling"] for f in listed(root)] == [None, None]
    assert step["action"] == "fix"
    ok(root, "finding", "dispute", TASK, "1", "--evidence", "the row is never read")
