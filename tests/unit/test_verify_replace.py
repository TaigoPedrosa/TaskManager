from datetime import UTC, datetime
from pathlib import Path

import pytest
from lifecycle_estate import add, prove
from support.leases import take_lease
from template_claims import claims_on
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import VerificationType
from taskmanager.core.models import Finding, NodeVerification
from taskmanager.core.status import Outcome, Severity, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.monitor import Monitor

runner = CliRunner()


class Clock:
    def now(self) -> datetime:
        return datetime(2030, 1, 1, tzinfo=UTC)

    def sleep(self, seconds: float) -> None:
        pass


def tm(estate: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    return result.exit_code, " ".join(result.output.split())


def row(claims: Claims, node: str = "T1") -> int:
    claims.nodes.add_verification(
        NodeVerification(
            node_id=node,
            verification_type=VerificationType.FILE_EXISTS,
            target_path="old.txt",
        )
    )
    return claims.nodes.get_verifications(node)[0].id or 0


def fixing(estate: Path) -> tuple[Claims, str, int]:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], status=Status.REVIEWED, outcome=Outcome.REJECT, checks=False)
    claims.nodes.add_finding(
        Finding(node_id="T1", severity=Severity.BLOCKING, at="a.py:f", breaks="it breaks")
    )
    vid = row(claims)
    lease = claims.start("T1", "fixer", "s1")
    assert lease.action == "fix"
    return claims, lease.token, vid


def implementing(estate: Path) -> tuple[Claims, str, int]:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], checks=False)
    vid = row(claims)
    prove(claims.nodes, "T1")
    return claims, claims.start("T1", "impl", "s1").token, vid


def replace(estate: Path, vid: int, token: str, finding: str = "1") -> tuple[int, str]:
    return tm(
        estate, "verify", "replace", "T1", str(vid), "--finding", finding, "--type", "file_exists",
        "--target", "new.txt", "--agent", "fixer", "--token", token,
    )  # fmt: skip


def test_replace_rewrites_the_row_in_place_under_a_fix_lease_and_the_monitor_prints_it(
    estate: Path,
) -> None:
    claims, token, vid = fixing(estate)

    code, output = replace(estate, vid, token)

    assert code == 0, output
    rows = claims.nodes.get_verifications("T1")
    assert [(v.id, v.target_path) for v in rows] == [(vid, "new.txt")]
    lines = Monitor(claims, Clock(), lambda: 0).batch(0, None).lines
    assert any(line.startswith("verify replace T1") for line in lines)


def test_replace_refuses_a_wrong_token_an_unknown_row_and_an_unknown_finding(
    estate: Path,
) -> None:
    claims, token, vid = fixing(estate)

    assert replace(estate, vid, "wrong")[0] == 1
    assert "no verification 99" in replace(estate, 99, token)[1]
    assert "no finding #7" in replace(estate, vid, token, "7")[1]
    assert claims.nodes.get_verifications("T1")[0].target_path == "old.txt"


def test_replace_refuses_an_implement_lease(estate: Path) -> None:
    claims, token, vid = implementing(estate)

    code, _ = replace(estate, vid, token)

    assert code == 1
    assert claims.nodes.get_verifications("T1")[0].target_path == "old.txt"


@pytest.mark.parametrize(
    "args",
    [
        ("section", "set", "T1:acceptance", "new text"),
        ("verify", "add", "T1", "--type", "file_exists", "--target", "x"),
        ("verify", "remove", "T1", "{vid}"),
        ("task", "update", "T1", "--no-review", "--no-fix"),
        ("task", "update", "T1", "--fix"),
    ],
)
def test_a_leased_brief_is_refused_without_the_token_and_written_with_it(
    estate: Path, args: tuple[str, ...]
) -> None:
    _, token, vid = implementing(estate)
    args = tuple(a.replace("{vid}", str(vid)) for a in args)

    code, output = tm(estate, *args)

    assert code == 1
    assert "only with that claim's --token" in output
    assert tm(estate, *args, "--token", token)[0] == 0


def test_an_expired_lease_and_a_node_without_one_take_a_write_without_the_token(
    estate: Path,
) -> None:
    claims, _, _ = implementing(estate)
    assert tm(estate, "task", "update", "T1", "--title", "renamed")[0] == 0
    claims.runtime.release_lease("T1")

    assert tm(estate, "section", "set", "T1:acceptance", "text")[0] == 0
    assert tm(estate, "task", "update", "T1", "--no-fix", "--no-review")[0] == 0


def test_a_lease_past_its_ttl_takes_a_write_without_the_token(estate: Path) -> None:
    claims, _, _ = implementing(estate)
    lease = claims.runtime.get_lease("T1")
    assert lease is not None
    claims.runtime.release_lease("T1")
    take_lease(
        claims.runtime,
        lease.model_copy(update={"last_heartbeat": datetime(2000, 1, 1, tzinfo=UTC)}),
        [],
    )

    assert tm(estate, "section", "set", "T1:acceptance", "text")[0] == 0
