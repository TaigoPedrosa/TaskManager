"""A COMPLETED spec or plan reopens to take new work, a plan moves with its tasks to another spec
that lands on the same branch, and an import never leaves a stored node under two parents."""

import shutil
from pathlib import Path

import pytest
from claims_estate import archive_template
from lifecycle_estate import (
    add,
    git,
    make_estate,
    on_branch,
    section,
    stored,
    unsynced,  # noqa: F401
)

from taskmanager.core import lifecycle
from taskmanager.core.enums import NodeKind
from taskmanager.core.lifecycle import Cycle, LifecycleError
from taskmanager.core.status import Merge, Status
from taskmanager.engine.archive import archive_spec
from taskmanager.engine.claims import Claims
from taskmanager.engine.operations import OperationError
from taskmanager.renderers.importers import BulkImporter

pytestmark = pytest.mark.usefixtures("unsynced")


def completed_spec(tmp_path: Path, *, branch: bool = False) -> Claims:
    """Spec S, COMPLETED, over plan P1, COMPLETED, over task T1, with S's own branch on api when
    `branch`; spec B, READY, over plan P2 holding task T2."""
    claims = make_estate(tmp_path)
    add(claims, "S", NodeKind.SPEC, status=Status.COMPLETED)
    add(claims, "P1", NodeKind.PLAN, parent="S", status=Status.COMPLETED)
    add(claims, "T1", parent="P1", status=Status.COMPLETED)
    add(claims, "B", NodeKind.SPEC)
    add(claims, "P2", NodeKind.PLAN, parent="B")
    add(claims, "T2", parent="P2", merge=Merge.PARENT)
    if branch:
        on_branch(claims.root / "api", "tm/S", "s.txt", "s\n")
    return claims


def parents(claims: Claims, node_id: str) -> list[str]:
    return claims.nodes.get_parent_ids(node_id)


def heads(claims: Claims) -> set[str]:
    return set(git(claims.root / "api", "branch", "--format=%(refname:short)").split())


def merge_note(claims: Claims, node_id: str) -> str:
    return section(claims, node_id, "merge")


def commands(claims: Claims, node_id: str) -> list[str]:
    return [e.command for e in claims.ops.ledger_repo.list_events(node_id)]


def test_a_completed_container_reopens_to_ready_even_with_every_child_completed() -> None:
    reopened = lifecycle.reopen(
        Cycle(Status.COMPLETED, container=True), children_all_completed=True
    )

    assert reopened.status == Status.READY


def test_a_completed_task_does_not_reopen() -> None:
    with pytest.raises(LifecycleError, match="this node is COMPLETED"):
        lifecycle.reopen(Cycle(Status.COMPLETED), children_all_completed=False)


def test_a_failed_container_with_every_child_completed_still_reopens_to_implemented() -> None:
    reopened = lifecycle.reopen(Cycle(Status.FAILED, container=True), children_all_completed=True)

    assert reopened.status == Status.IMPLEMENTED


def test_reopening_a_completed_spec_whose_branch_never_landed_sets_it_aside(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path, branch=True)

    assert claims.reopen("S", "ring 1 lands under the dossier") == Status.READY

    assert [stored(claims, i).status for i in ("S", "P1", "T1")] == [
        Status.READY,
        Status.COMPLETED,
        Status.COMPLETED,
    ]
    assert stored(claims, "S").on_target is False
    assert {"tm/S", "tm/S@1"} & heads(claims) == {"tm/S@1"}
    merge = merge_note(claims, "S")
    assert "api: tm/S held commits origin/main lacks, set aside as tm/S@1" in merge
    assert "retired:" not in merge
    assert commands(claims, "S")[0] == "task reopen"


def test_a_plan_imported_under_a_completed_spec_is_refused_naming_the_reopen(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path)
    doc = {"spec": {"id": "S"}, "plans": [{"id": "P3", "title": "P3"}]}

    with pytest.raises(ValueError, match="S is COMPLETED; reopen S first, or file a new plan"):
        BulkImporter(claims.nodes).import_dict(doc)
    assert claims.nodes.get_node("P3") is None


def test_a_plan_imported_under_a_reopened_spec_lands_under_it(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)
    claims.reopen("S", "ring 1 lands under the dossier")

    BulkImporter(claims.nodes).import_dict(
        {"spec": {"id": "S"}, "plans": [{"id": "P3", "title": "P3"}]}
    )

    assert parents(claims, "P3") == ["S"]
    assert (stored(claims, "S").status, stored(claims, "P1").status) == (
        Status.READY,
        Status.COMPLETED,
    )


def test_reopening_an_archived_spec_names_the_unarchive(
    tmp_path: Path, estate_template: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    claims = completed_spec(tmp_path)
    shutil.copy(
        archive_template(estate_template, tmp_path_factory) / ".taskmanager" / "archive.db",
        claims.root / ".taskmanager" / "archive.db",
    )
    archive_spec(claims.root, "S")

    with pytest.raises(OperationError, match="'S' is archived: run tm spec unarchive S"):
        claims.reopen("S", "ring 1 lands under the dossier")


def test_a_plan_moves_to_a_reopened_spec_with_its_tasks_and_rolls_its_old_spec_up(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path)
    add(claims, "P4", NodeKind.PLAN, parent="B", status=Status.COMPLETED)
    claims.reopen("S", "ring 1 lands under the dossier")

    claims.ops.move_plan("P2", "S")

    assert (parents(claims, "P2"), parents(claims, "T2")) == (["S"], ["P2"])
    assert claims.nodes.get_children("B") == ["P4"]
    assert stored(claims, "S").status == Status.READY
    event = claims.ops.ledger_repo.list_events("P2")[0]
    assert (event.command, event.payload) == ("plan_move", {"from": "B", "to": "S"})
    assert commands(claims, "B")[0] == "rollup"


def test_a_plan_moved_under_a_completed_spec_is_refused(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)

    with pytest.raises(OperationError, match="S is COMPLETED; reopen S first"):
        claims.ops.move_plan("P2", "S")
    assert parents(claims, "P2") == ["B"]


def test_a_plan_moved_to_a_spec_landing_elsewhere_is_refused_and_nothing_moves(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path)
    add(claims, "R", NodeKind.SPEC)
    claims.nodes.save_node(
        stored(claims, "R").model_copy(update={"frontmatter": {"land_on": "release"}})
    )

    with pytest.raises(OperationError, match="P2 lands on main and R on release"):
        claims.ops.move_plan("P2", "R")
    assert parents(claims, "P2") == ["B"]
    assert "plan_move" not in commands(claims, "P2")


def test_a_plan_move_names_a_wrong_or_missing_end(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)
    ends = [
        ("T2", "S", "'T2' is not a plan"),
        ("P2", "P1", "'P1' is not a spec"),
        ("NOPE", "S", "Plan 'NOPE' not found"),
        ("P2", "NOPE", "Spec 'NOPE' not found"),
    ]

    for node_id, parent_id, error in ends:
        with pytest.raises(OperationError, match=error):
            claims.ops.move_plan(node_id, parent_id)
    assert parents(claims, "P2") == ["B"]


def test_an_import_naming_a_stored_plan_under_another_spec_is_refused(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)
    claims.reopen("S", "ring 1 lands under the dossier")

    with pytest.raises(
        ValueError, match=r"'P2' sits under 'B', not 'S'; move it with `tm plan move P2 --spec S`"
    ):
        BulkImporter(claims.nodes).import_dict({"spec": {"id": "S"}, "plans": [{"id": "P2"}]})
    assert parents(claims, "P2") == ["B"]


def test_an_import_naming_a_stored_task_under_another_plan_is_refused(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)
    add(claims, "P5", NodeKind.PLAN, parent="B")

    with pytest.raises(ValueError, match=r"move it with `tm task move T2 --plan P5`"):
        BulkImporter(claims.nodes).import_dict(
            {"spec": {"id": "B"}, "plans": [{"id": "P5", "tasks": [{"id": "T2"}]}]}
        )
    assert parents(claims, "T2") == ["P2"]


def test_an_import_naming_a_stored_task_under_a_spec_is_refused_with_no_command(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path)

    with pytest.raises(ValueError, match="'T2' sits under 'P2', not 'B'; an import never moves"):
        BulkImporter(claims.nodes).import_dict({"spec": {"id": "B"}, "tasks": [{"id": "T2"}]})
    assert parents(claims, "T2") == ["P2"]


def test_an_import_restating_a_stored_plan_under_its_own_spec_updates_it(tmp_path: Path) -> None:
    claims = completed_spec(tmp_path)

    imported = BulkImporter(claims.nodes).import_dict(
        {"spec": {"id": "B"}, "plans": [{"id": "P2", "title": "renamed"}]}
    )

    assert imported.updated == ["B", "P2"]
    assert (parents(claims, "P2"), stored(claims, "P2").title) == (["B"], "renamed")


def test_an_import_places_a_stored_plan_with_no_spec_under_the_one_it_names(
    tmp_path: Path,
) -> None:
    claims = completed_spec(tmp_path)
    add(claims, "P0", NodeKind.PLAN)

    BulkImporter(claims.nodes).import_dict({"spec": {"id": "B"}, "plans": [{"id": "P0"}]})

    assert parents(claims, "P0") == ["B"]
