import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from lifecycle_estate import add, proved, worked
from template_claims import claims_on
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.models import Finding, Job
from taskmanager.core.status import JobKind, JobState, Outcome, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError
from taskmanager.web.app import create_app

runner = CliRunner()
NAMES_THE_CLAIM = "--agent <name> --token <token>"


def tm(estate: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    return result.exit_code, " ".join(result.output.split())


def implementing(estate: Path) -> tuple[Claims, str]:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"])
    return claims, claims.start("T1", "impl", "s1").token


def reviewing(estate: Path) -> tuple[Claims, str]:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], status=Status.IMPLEMENTED)
    return claims, claims.start("T1", "rev", "s1").token


def beat(estate: Path, node: str = "T1") -> datetime:
    with closing(sqlite3.connect(estate / ".taskmanager" / "state.db")) as db:
        (stamp,) = db.execute(
            "SELECT last_heartbeat FROM leases WHERE task_id = ?", (node,)
        ).fetchone()
    return datetime.fromisoformat(stamp)


def age(estate: Path, seconds: int, node: str = "T1") -> datetime:
    """Moves the lease's last heartbeat `seconds` into the past and returns the stamp."""
    old = datetime.now(tz=UTC) - timedelta(seconds=seconds)
    with closing(sqlite3.connect(estate / ".taskmanager" / "state.db")) as db, db:
        db.execute(
            "UPDATE leases SET last_heartbeat = ? WHERE task_id = ?", (old.isoformat(), node)
        )
    return old


IMPLEMENT_VERBS = [
    ("task", "complete", "T1"),
    ("task", "release", "T1"),
    ("task", "heartbeat", "T1"),
    ("task", "declare", "T1", "--add", "b.py"),
    ("finding", "close", "T1", "1", "--commit", "HEAD"),
    ("finding", "dispute", "T1", "1", "--evidence", "it is scoped"),
    ("note", "add", "T1", "one line"),
]

REVIEW_VERBS = [
    ("task", "review", "T1", "--approve", "--clean"),
    ("task", "release", "T1"),
    ("finding", "add", "T1", "--at", "a.py:1", "--breaks", "it breaks", "--blocking"),
    ("finding", "reopen", "T1", "1"),
]


@pytest.mark.parametrize("argv", IMPLEMENT_VERBS, ids=lambda a: " ".join(a[:2]))
def test_an_implement_step_refuses_each_owned_verb_without_the_token(
    estate: Path, argv: tuple[str, ...]
) -> None:
    claims, token = implementing(estate)

    code, output = tm(estate, *argv)

    assert code == 1 and NAMES_THE_CLAIM in output, output
    assert claims.nodes.get_node("T1").status == Status.IMPLEMENTING
    assert claims.runtime.get_lease("T1").token == token


@pytest.mark.parametrize("argv", REVIEW_VERBS, ids=lambda a: " ".join(a[:2]))
def test_a_review_step_refuses_each_owned_verb_without_the_token(
    estate: Path, argv: tuple[str, ...]
) -> None:
    claims, _ = reviewing(estate)

    code, output = tm(estate, *argv)

    assert code == 1 and NAMES_THE_CLAIM in output, output
    assert claims.nodes.get_node("T1").status == Status.REVIEWING


def test_a_flagless_close_is_refused_and_the_claims_token_closes_it(estate: Path) -> None:
    claims, token = implementing(estate)
    worked(claims, "T1")
    proved(claims, "T1")

    code, output = tm(estate, "task", "complete", "T1")
    assert (code, NAMES_THE_CLAIM in output) == (1, True), output
    assert tm(estate, "task", "complete", "T1", "--agent", "impl", "--token", token)[0] == 0
    assert claims.nodes.get_node("T1").status == Status.IMPLEMENTED


def test_a_section_append_on_a_node_with_a_live_step_needs_the_claims_token(estate: Path) -> None:
    claims, token = implementing(estate)

    code, output = tm(estate, "section", "append", "T1:merge", "an entry")
    assert code == 1 and "that claim's --token" in output and NAMES_THE_CLAIM in output, output
    assert claims.nodes.get_section("T1", "merge") is None
    assert tm(estate, "section", "append", "T1:merge", "an entry", "--token", token)[0] == 0
    section = claims.nodes.get_section("T1", "merge")
    assert section is not None and section.content.endswith(" an entry")


def test_a_section_append_on_a_node_with_no_step_or_no_node_needs_no_token(estate: Path) -> None:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"])

    assert tm(estate, "section", "append", "T1:merge", "an entry")[0] == 0
    code, output = tm(estate, "section", "append", "NOPE:merge", "an entry")
    assert code == 1 and "No node 'NOPE'" in output


def test_a_job_resume_without_the_token_is_refused(estate: Path) -> None:
    claims, _ = implementing(estate)
    job = claims.jobs.create(Job(kind=JobKind.MERGE, node_id="T1", repo="api", target="main"))
    claims.jobs.set_state(
        job.model_copy(update={"state": JobState.NEEDS_AGENT, "result": {"reason": "conflict"}})
    )

    code, output = tm(estate, "job", "resume", job.id)

    assert code == 1 and NAMES_THE_CLAIM in output, output
    stored = claims.jobs.get(job.id)
    assert stored is not None and stored.state == JobState.NEEDS_AGENT


def test_a_verify_replace_without_the_token_is_refused(estate: Path) -> None:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], status=Status.REVIEWED, outcome=Outcome.REJECT)
    claims.nodes.add_finding(
        Finding(node_id="T1", severity=Severity.BLOCKING, at="a.py:f", breaks="it breaks")
    )
    claims.start("T1", "fixer", "s1")

    code, output = tm(
        estate, "verify", "replace", "T1", "1", "--finding", "1", "--type", "file_exists",
        "--target", "x",
    )  # fmt: skip

    assert code == 1 and NAMES_THE_CLAIM in output, output


@pytest.mark.parametrize(
    "argv",
    [
        ("note", "add", "T1", "one line"),
        ("task", "declare", "T1", "--add", "b.py"),
        ("section", "append", "T1:merge", "an entry"),
        ("section", "set", "T1:acceptance", "text"),
        ("task", "heartbeat", "T1"),
    ],
    ids=lambda a: " ".join(a[:2]),
)
def test_an_owned_command_that_passes_renews_the_lease(estate: Path, argv: tuple[str, ...]) -> None:
    _, token = implementing(estate)
    old = age(estate, 3600)

    named = () if argv[0] == "section" else ("--agent", "impl")

    code, output = tm(estate, *argv, *named, "--token", token)

    assert code == 0, output
    assert beat(estate) > old + timedelta(seconds=3000)


def test_an_owned_finding_add_renews_the_review_lease(estate: Path) -> None:
    claims, token = reviewing(estate)
    old = age(estate, 600)

    code, output = tm(
        estate, "finding", "add", "T1", "--at", "a.py:1", "--breaks", "it breaks", "--blocking",
        "--agent", "rev", "--token", token,
    )  # fmt: skip

    assert code == 0, output
    assert beat(estate) > old + timedelta(seconds=500)
    assert claims.nodes.get_findings("T1")[0].breaks == "it breaks"


def test_a_command_the_check_refuses_leaves_the_lease_unrenewed(estate: Path) -> None:
    claims, token = implementing(estate)
    old = age(estate, 3600)

    for flags in (("--agent", "intruder", "--token", token), ("--token", "not-this-claim")):
        assert tm(estate, "note", "add", "T1", "one line", *flags)[0] == 1
    assert claims.nodes.get_notes("T1") == []
    assert beat(estate) == old


def test_a_lapsed_lease_is_recovered_by_its_expiry_and_its_token_closes_nothing(
    estate: Path,
) -> None:
    claims, token = implementing(estate)
    ttl = claims.runtime.get_lease("T1").ttl_seconds
    age(estate, ttl + 60)

    code, output = tm(estate, "task", "complete", "T1", "--agent", "impl", "--token", token)
    assert code == 1 and "holds no live lease" in output, output
    assert claims.sweep() == ["T1"]
    assert claims.nodes.get_node("T1").status == Status.READY
    assert claims.runtime.get_lease("T1") is None


def test_the_owner_taking_the_step_back_from_the_web_needs_no_token(estate: Path) -> None:
    claims, _ = implementing(estate)
    headers = {"content-type": "application/json"}

    with TestClient(create_app(estate)) as client:
        assert client.delete("/api/nodes/T1/lease", headers=headers).status_code == 200
        assert claims.nodes.get_node("T1").status == Status.READY
        refused = client.delete("/api/nodes/T1/lease", headers=headers)
    assert refused.status_code == 409 and "holds no lease" in refused.text


def test_own_names_the_agent_that_does_not_hold_the_step(estate: Path) -> None:
    claims, token = implementing(estate)
    lease = claims.runtime.get_lease("T1")

    with pytest.raises(OperationError, match="intruder holds no live lease"):
        claims.own("T1", lease, "intruder", token)
    with pytest.raises(OperationError, match="another claim holds it now"):
        claims.own("T1", lease, "impl", "not-this-claim")
    with pytest.raises(OperationError, match="pass --agent <name> --token <token>"):
        claims.own("T1", lease, "impl", None)
    claims.own("T1", lease, None, token)
