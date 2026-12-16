import importlib

import pytest
from support.reexports import imported_through, reexports

CORE_NAMES = {
    "GUIDE_NODE",
    "GitBranchFacts",
    "MERGE_REFUSAL",
    "OperationError",
    "VerifiedSet",
    "_CONFLICT_RULES",
    "_SLUG_RE",
    "_merge_on",
    "_log",
    "check_slug",
    "child_defaults",
    "is_owed_key",
    "owed_refusal",
    "parse_merge",
    "validated_write",
}

MIXINS = {
    "nodes": "NodeWrites",
    "sections": "SectionWrites",
    "verifications": "VerificationWrites",
    "conditions": "ConditionWrites",
    "decisions": "DecisionWrites",
    "attachments": "AttachmentWrites",
}


@pytest.mark.parametrize("name", sorted(CORE_NAMES))
def test_each_module_level_name_lives_in_core(name):
    core = importlib.import_module("taskmanager.engine.operations.core")
    assert hasattr(core, name)


@pytest.mark.parametrize(("module", "mixin"), MIXINS.items())
def test_operations_is_composed_from_each_modules_mixin(module, mixin):
    package = importlib.import_module("taskmanager.engine.operations")
    home = importlib.import_module(f"taskmanager.engine.operations.{module}")
    assert issubclass(package.Operations, getattr(home, mixin))


def test_with_actor_keeps_the_composed_class():
    package = importlib.import_module("taskmanager.engine.operations")
    ops = package.Operations.__new__(package.Operations)
    for attr in ("node_repo", "runtime_repo", "ledger_repo", "verification_engine", "job_repo"):
        setattr(ops, attr, object())
    assert type(ops.with_actor("someone")) is package.Operations


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.engine.operations") - imported_through(
        "taskmanager.engine.operations"
    )
    assert not extra, sorted(extra)
