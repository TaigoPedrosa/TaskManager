import importlib
from pathlib import Path

import pytest
from support.reexports import imported_through, reexports

from taskmanager.core import models
from taskmanager.core.enums import NodeKind
from taskmanager.core.status import DecisionStatus, Severity, Status


def test_the_package_holds_one_module_per_record_family() -> None:
    for family in ("node", "findings", "verification", "runtime", "ledger"):
        assert importlib.import_module(f"taskmanager.core.models.{family}")
    assert not (Path(models.__file__).parent.parent / "models.py").exists()


def test_a_node_validator_passes_a_value_that_is_not_a_mapping_through() -> None:
    assert models.Node._review_defaults_by_kind("raw") == "raw"


def test_a_decision_cannot_hold_a_task_status_and_a_task_cannot_hold_a_decision_status() -> None:
    with pytest.raises(ValueError, match="cannot hold status"):
        models.Node(id="D", kind=NodeKind.DECISION, title="D", status=Status.READY)
    with pytest.raises(ValueError, match="cannot hold status"):
        models.Node(id="T", kind=NodeKind.TASK, title="T", status=DecisionStatus.OPEN)


def _landed_container(kind: NodeKind, on_target: bool) -> models.Node:
    return models.Node(
        id="C",
        kind=kind,
        title="C",
        status=Status.LANDED if on_target else Status.READY,
    )


def test_backup_of_reads_the_retired_branch_before_the_backup_one() -> None:
    container = _landed_container(NodeKind.SPEC, True)
    merge = "backup: b1\nretired: r1\n"
    assert models.backup_of(container, merge) == "r1"
    assert models.backup_of(container, "backup: b1\n") == "b1"


def test_backup_of_is_none_when_nothing_landed_on_a_branch_or_the_node_is_no_landed_container() -> (
    None
):
    container = _landed_container(NodeKind.SPEC, True)
    assert models.backup_of(container, "retired: r1\n") is None
    assert models.backup_of(container, "") is None
    assert models.backup_of(_landed_container(NodeKind.TASK, True), "backup: b\n") is None
    assert models.backup_of(_landed_container(NodeKind.SPEC, False), "backup: b\n") is None


def test_a_decision_with_no_status_opens() -> None:
    node = models.Node(id="D", kind=NodeKind.DECISION, title="D")
    assert node.status == DecisionStatus.OPEN


def test_a_finding_keeps_no_rule_of_its_own() -> None:
    with pytest.raises(ValueError, match="rule"):
        models.Finding(node_id="T", severity=Severity.MINOR, at="a", breaks="b", rule="r")


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.core.models") - imported_through("taskmanager.core.models")
    assert not extra, sorted(extra)
