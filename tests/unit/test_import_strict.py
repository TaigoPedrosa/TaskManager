import json
from pathlib import Path
from typing import Any

import pytest
from import_seed import seed_import
from support.closing import closed_with_test
from typer.testing import CliRunner

from taskmanager.cli.main import app
from taskmanager.core.enums import LedgerCommand
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.di.container import create_container

runner = CliRunner()

PLAN = {
    "spec": {"id": "S", "title": "S"},
    "plans": [{"id": "S-P", "title": "P", "tasks": [{"id": "S-P-a", "title": "a"}]}],
}


def tm_import(root: Path, document: dict[str, Any], *flags: str) -> Any:
    path = root.parent / "doc.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return runner.invoke(app, ["import", "-f", str(path), "-C", str(root), *flags])


def stated_plan(task: dict[str, Any] | None = None, **plan: Any) -> dict[str, Any]:
    """The document's plan with its task, each carrying the keys given."""
    return {
        "spec": {"id": "S", "title": "S"},
        "plans": [
            {
                "id": "S-P",
                "title": "P",
                **plan,
                "tasks": [{"id": "S-P-a", "title": "a", **(task or {})}],
            }
        ],
    }


def task_doc(**stated: Any) -> dict[str, Any]:
    task = {"id": "S-P-a", **stated}
    return {"spec": {"id": "S"}, "plans": [{"id": "S-P", "tasks": [task]}]}


@pytest.mark.parametrize(
    "key,value",
    [
        ("kind", "task"),
        ("status", "READY"),
        ("outcome", "approve"),
        ("verdict", "approve"),
        ("review_cycles", 1),
        ("merge_attempts", 1),
        ("step_failures", 1),
        ("investigations", 1),
        ("resume_at", "REVIEWED"),
        ("fix_for", "approve"),
        ("claimed_from", "READY"),
    ],
)
def test_import_refuses_each_key_a_step_writes_naming_it(
    estate: Path, key: str, value: object
) -> None:
    result = tm_import(estate, {**PLAN, "tasks": [{"id": "S-b", "title": "b", key: value}]})

    assert result.exit_code == 1
    assert f"task S-b: {key}" in result.stderr


def test_a_refused_key_writes_nothing(estate: Path) -> None:
    assert tm_import(estate, task_doc(title="a", status="IMPLEMENTED")).exit_code == 1

    created = tm_import(estate, PLAN)

    assert "created: S, S-P, S-P-a" in created.stdout


def test_import_names_every_node_that_states_a_step_written_key(estate: Path) -> None:
    document = {
        **stated_plan({"verdict": "approve"}),
        "tasks": [{"id": "S-b", "title": "b", "status": "READY"}],
    }

    result = tm_import(estate, document)

    assert result.exit_code == 1
    assert "task S-P-a: verdict; task S-b: status" in result.stderr


def test_importing_the_same_document_again_changes_nothing_and_is_accepted(estate: Path) -> None:
    assert tm_import(estate, PLAN).exit_code == 0

    assert tm_import(estate, PLAN).exit_code == 0


def test_importing_over_a_node_past_ready_is_refused_naming_it(estate: Path) -> None:
    seed_import(estate, stated_plan({"status": "IMPLEMENTED"}))

    result = tm_import(estate, PLAN)

    assert result.exit_code == 1
    assert "task S-P-a is IMPLEMENTED" in result.stderr


def test_a_document_that_names_only_the_ids_of_a_started_parent_places_children_under_it(
    estate: Path,
) -> None:
    seed_import(estate, stated_plan(status="IMPLEMENTED"))
    document = {
        "spec": {"id": "S"},
        "plans": [{"id": "S-P", "tasks": [{"id": "S-P-b", "title": "b"}]}],
    }

    result = tm_import(estate, document)

    assert result.exit_code == 0, result.stderr
    assert "created: S-P-b" in result.stdout


def test_importing_over_a_node_amended_by_a_command_is_refused_naming_it(estate: Path) -> None:
    assert tm_import(estate, PLAN).exit_code == 0
    section = ["section", "set", "S-P-a:notes", "text", "-C", str(estate)]
    assert runner.invoke(app, section).exit_code == 0

    result = tm_import(estate, PLAN)

    assert result.exit_code == 1
    assert "task S-P-a was changed by section_set" in result.stderr


def test_an_import_that_leaves_a_node_out_does_not_clear_its_amendment(
    estate: Path,
) -> None:
    assert tm_import(estate, PLAN).exit_code == 0
    section = ["section", "set", "S-P-a:notes", "text", "-C", str(estate)]
    assert runner.invoke(app, section).exit_code == 0
    assert tm_import(estate, task_doc(title="renamed")).exit_code == 1
    assert (
        tm_import(estate, {"spec": {"id": "S"}, "plans": [{"id": "S-P", "tasks": []}]}).exit_code
        == 0
    )

    assert tm_import(estate, task_doc(title="renamed")).exit_code == 1


def test_a_node_created_by_its_own_command_may_be_imported_over(estate: Path) -> None:
    for args in (
        ["spec", "add", "Spec", "--slug", "S1"],
        ["plan", "add", "Plan", "--spec", "S1", "--slug", "P1"],
    ):
        assert runner.invoke(app, [*args, "-C", str(estate)]).exit_code == 0

    result = tm_import(estate, {"spec": {"id": "S1", "title": "Renamed"}})

    assert result.exit_code == 0, result.stderr


def test_a_probe_of_a_node_does_not_count_as_an_amendment(estate: Path) -> None:
    assert tm_import(estate, PLAN).exit_code == 0
    ledger = closed_with_test(create_container(estate)).get(LedgerRepository)
    from taskmanager.core.models import LedgerEvent

    ledger.append(
        LedgerEvent(actor_id="cli", command=LedgerCommand.VERIFICATION_RUN, target_id="S-P-a")
    )

    assert tm_import(estate, PLAN).exit_code == 0


def test_an_answered_decision_is_refused_and_an_open_one_is_accepted(estate: Path) -> None:
    decision = {"id": "D1", "title": "which"}
    assert tm_import(estate, {"decisions": [decision]}).exit_code == 0
    assert tm_import(estate, {"decisions": [decision]}).exit_code == 0
    seed_import(estate, {"decisions": [{**decision, "status": "ANSWERED"}]})

    result = tm_import(estate, {"decisions": [decision]})

    assert result.exit_code == 1
    assert "decision D1 is ANSWERED" in result.stderr


def test_a_dry_run_refuses_what_an_import_refuses(estate: Path) -> None:
    result = tm_import(estate, task_doc(title="a", status="READY"), "--dry-run")

    assert result.exit_code == 1
    assert "task S-P-a: status" in result.stderr


def test_each_imported_node_gets_its_own_import_row_and_an_empty_document_one_for_none(
    estate: Path,
) -> None:
    assert tm_import(estate, PLAN).exit_code == 0
    assert tm_import(estate, {}).exit_code == 0

    ledger = closed_with_test(create_container(estate)).get(LedgerRepository)
    targets = [e.target_id for e in ledger.list_events(limit=100) if e.command == "import"]

    assert sorted(targets, key=str) == [None, "S", "S-P", "S-P-a"]


def test_restore_states_what_an_import_refuses(estate: Path, tmp_path: Path) -> None:
    seed_import(estate, stated_plan({"status": "FAILED", "investigations": 2}))
    out = tmp_path / "export"
    assert runner.invoke(app, ["export", str(out), "-C", str(estate)]).exit_code == 0
    target = tmp_path / "target"
    target.mkdir()
    assert runner.invoke(app, ["init", "-C", str(target)]).exit_code == 0

    restored = runner.invoke(app, ["restore", str(out), "-C", str(target)])

    assert restored.exit_code == 0, restored.output
    got = runner.invoke(app, ["task", "get", "S-P-a", "--json", "-C", str(target)])
    assert json.loads(got.stdout)["investigations"] == 2
