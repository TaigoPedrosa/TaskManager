"""A container's landing and `tm verify run <container>` run one row set: the container's own
rows and every counted descendant task's, each labelled by its node."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from lifecycle_estate import add, branch_at, gated, git, make_estate, unsynced  # noqa: F401
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import NodeKind, VerificationType
from taskmanager.core.models import NodeVerification
from taskmanager.core.models.verification import VerificationRecord
from taskmanager.core.status import Merge, Status
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations.core import OperationError

pytestmark = pytest.mark.usefixtures("unsynced")
runner = CliRunner()


def check(claims: Claims, node_id: str, target: str) -> None:
    claims.nodes.add_verification(
        NodeVerification(
            node_id=node_id, verification_type=VerificationType.FILE_EXISTS, target_path=target
        )
    )


def plan(tmp_path: Path) -> tuple[Claims, Path]:
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "P", NodeKind.PLAN)
    add(claims, "P-a", parent="P", merge=Merge.PARENT, checks=False)
    add(claims, "P-b", parent="P", merge=Merge.PARENT, checks=False)
    check(claims, "P", "README.md")
    check(claims, "P-a", "a.txt")
    check(claims, "P-b", "b.txt")
    return claims, tmp_path / "estate"


def test_a_containers_set_is_its_own_rows_then_each_descendant_tasks(tmp_path: Path) -> None:
    claims, _ = plan(tmp_path)

    rows, repo_for = claims.ops.verification_set("P")

    assert [(v.node_id, v.target_path) for v in rows] == [
        ("P", "README.md"),
        ("P-a", "a.txt"),
        ("P-b", "b.txt"),
    ]
    assert repo_for == {"P": "api", "P-a": "api", "P-b": "api"}


def test_a_set_aside_task_and_a_nested_containers_own_rows_stay_out_of_the_set(
    tmp_path: Path,
) -> None:
    claims, _ = plan(tmp_path)
    add(claims, "P-c", parent="P", merge=Merge.PARENT, status=Status.ABANDONED, checks=False)
    check(claims, "P-c", "gone.txt")
    add(claims, "Q", NodeKind.PLAN, parent="P")
    check(claims, "Q", "q.txt")

    rows, _ = claims.ops.verification_set("P")

    assert [v.node_id for v in rows] == ["P", "P-a", "P-b"]


def test_a_tasks_set_is_its_own_rows(tmp_path: Path) -> None:
    claims, _ = plan(tmp_path)

    rows, repo_for = claims.ops.verification_set("P-a")

    assert [v.target_path for v in rows] == ["a.txt"]
    assert repo_for == {"P-a": "api"}


def test_a_set_for_an_unknown_node_is_refused(tmp_path: Path) -> None:
    claims, _ = plan(tmp_path)

    with pytest.raises(OperationError, match="'NOPE' not found"):
        claims.ops.verification_set("NOPE")


def test_a_containers_landing_run_labels_each_row_by_its_node(tmp_path: Path) -> None:
    claims, root = plan(tmp_path)
    branch_at(root / "api", "tm/P")

    done = claims.verify("P", "tm/P", "api")

    assert not done.passed
    lines = done.report.splitlines()
    assert [line.split(" ")[:3] for line in lines] == [
        ["PASS", "file_exists", "[P]"],
        ["FAIL", "file_exists", "[P-a]"],
        ["FAIL", "file_exists", "[P-b]"],
    ]


def test_a_tasks_landing_run_labels_nothing(tmp_path: Path) -> None:
    claims, root = plan(tmp_path)
    branch_at(root / "api", "tm/P-a")

    done = claims.verify("P-a", "tm/P-a", "api")

    assert done.report.startswith("FAIL file_exists a.txt")


def test_verify_run_of_a_container_runs_the_set_its_landing_runs(tmp_path: Path) -> None:
    _claims, root = plan(tmp_path)
    branch_at(root / "api", "tm/P")

    res = runner.invoke(app, ["verify", "run", "P", "--ref", "tm/P", "-C", str(root)])

    assert res.exit_code == 1, res.output
    lines = res.output.splitlines()
    assert "P-a:" in lines and "P-b:" in lines and "P:" not in lines
    assert sum(line.startswith(("PASS", "FAIL")) for line in lines) == 3
    assert "README.md" in res.output and "a.txt" in res.output and "b.txt" in res.output


def test_verify_run_of_a_task_prints_no_node_label(tmp_path: Path) -> None:
    _claims, root = plan(tmp_path)
    branch_at(root / "api", "tm/P-a")

    res = runner.invoke(app, ["verify", "run", "P-a", "--ref", "tm/P-a", "-C", str(root)])

    assert res.exit_code == 1, res.output
    assert "P-a:" not in res.output


def carried(tmp_path: Path) -> Claims:
    """Spec S holds plan P, which merges on S; A merges on P and B on S, each with one row."""
    claims = make_estate(tmp_path, config=gated("api"))
    add(claims, "S", NodeKind.SPEC)
    add(claims, "P", NodeKind.PLAN, parent="S", merge=Merge.PARENT)
    add(claims, "P-a", parent="P", merge=Merge.PARENT, checks=False)
    add(claims, "P-b", parent="P", merge=Merge.SPEC, checks=False)
    check(claims, "S", "s.txt")
    check(claims, "P", "README.md")
    check(claims, "P-a", "a.txt")
    check(claims, "P-b", "b.txt")
    return claims


def test_a_parent_merging_plan_leaves_out_a_merge_spec_tasks_rows(tmp_path: Path) -> None:
    claims = carried(tmp_path)

    rows, repo_for = claims.ops.verification_set("P")

    assert [v.node_id for v in rows] == ["P", "P-a"]
    assert repo_for == {"P": "api", "P-a": "api"}


def test_a_container_landing_on_the_target_keeps_every_descendants_rows(tmp_path: Path) -> None:
    claims = carried(tmp_path)

    rows, _ = claims.ops.verification_set("S")

    assert [v.node_id for v in rows] == ["S", "P-a", "P-b"]


def test_a_plan_close_needs_no_result_for_a_task_it_does_not_carry(tmp_path: Path) -> None:
    claims = carried(tmp_path)
    root = tmp_path / "estate"
    branch_at(root / "api", "tm/P")
    tip = git(root / "api", "rev-parse", "tm/P")
    for node_id in ("P", "P-a"):
        claims.nodes.add_verification_results(
            [
                VerificationRecord(
                    node_id=node_id,
                    row_key=v.row_key,
                    commit_sha=tip,
                    on_own_branch=True,
                    passed=True,
                    timed_out=False,
                    ran_at=datetime.now(tz=UTC),
                    ran_by="t",
                )
                for v in claims.nodes.get_verifications(node_id)
            ]
        )

    claims._require_green_tip(claims.node("P"))
