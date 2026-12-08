"""Each selection submodule holds the code of its subject."""

import importlib

import pytest
from support.reexports import imported_through, reexports

OWNERS = {
    "holds_before": ["blocked_reason_before_condition", "_set_aside_ancestor", "_LIVE_JOBS"],
    "holds_after": ["blocked_reason_after_condition", "blocked_reason", "gated_repos", "repos_of"],
    "candidates": ["next_step", "candidates", "Candidate", "_in_scope", "_reserved", "_STAGE"],
    "select": ["free_width", "select", "Selection"],
}


@pytest.mark.parametrize(("module", "names"), OWNERS.items())
def test_each_submodule_holds_the_code_of_its_subject(module: str, names: list[str]) -> None:
    sub = importlib.import_module(f"taskmanager.engine.selection.{module}")

    for name in names:
        assert hasattr(sub, name), f"{module}.{name}"


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.engine.selection") - imported_through(
        "taskmanager.engine.selection"
    )
    assert not extra, sorted(extra)
