from pathlib import Path

from lifecycle_estate import add
from template_claims import claims_on
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import LedgerCommand, VerificationType
from taskmanager.core.models import NodeVerification

runner = CliRunner()


def tm(estate: Path, *args: str) -> tuple[int, str]:
    result = runner.invoke(app, [*args, "-C", str(estate)])
    return result.exit_code, " ".join(result.output.split())


def test_a_duplicate_verify_add_exits_1_naming_the_stored_row(estate: Path) -> None:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], checks=False)
    args = ("verify", "add", "T1", "--type", "file_exists", "--target", "a.py")

    assert tm(estate, *args)[0] == 0
    stored = claims.nodes.get_verifications("T1")
    assert len(stored) == 1

    code, output = tm(estate, *args)

    assert code == 1
    assert f"T1 already holds this file_exists verification (id {stored[0].id}); nothing added" in (
        output
    )
    assert len(claims.nodes.get_verifications("T1")) == 1
    adds = [
        e
        for e in claims.ops.ledger_repo.list_events("T1")
        if e.command == LedgerCommand.VERIFICATION_ADD
    ]
    assert len(adds) == 1


def test_a_codegraph_query_differing_only_in_flags_names_the_stored_row(estate: Path) -> None:
    claims = claims_on(estate)
    add(claims, "T1", files=["a.py"], checks=False)
    claims.nodes.add_verification(
        NodeVerification(
            node_id="T1",
            verification_type=VerificationType.CODEGRAPH_QUERY,
            target_path="Foo",
            expected_pattern="Foo",
            codegraph_query_json='{"kind": "function"}',
        )
    )
    stored = claims.nodes.get_verifications("T1")[0]

    code, output = tm(
        estate,
        *("verify", "add", "T1", "--type", "codegraph_query", "--target", "Foo"),
        *("--pattern", "Foo", "--query-json", '{"kind": "class"}'),
    )

    assert code == 1
    assert f"(id {stored.id}); nothing added" in output
