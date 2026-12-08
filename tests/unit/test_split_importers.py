import importlib

import pytest
from support.reexports import imported_through, reexports

HOMES = {
    "bulk": {"BulkImporter", "Imported"},
    "nodes": {"REFUSED", "_optional"},
}

MIXIN_HOMES = {
    "nodes": "NodeParsing",
    "verifications": "VerificationParsing",
    "edges": "EdgeRules",
    "findings": "FindingParsing",
}

PARSERS = {
    "nodes": {"_parse_node", "_parse_status", "_parse_sections", "_parse_condition"},
    "verifications": {"_parse_verification"},
    "edges": {"_parse_dep", "_reparents", "_refuse_reparent"},
    "findings": {"_parse_finding", "_parse_note"},
}


@pytest.mark.parametrize(("module", "names"), HOMES.items())
def test_each_name_lives_in_the_submodule_of_its_subject(module, names):
    home = importlib.import_module(f"taskmanager.renderers.importers.{module}")
    for name in names:
        assert hasattr(home, name)


@pytest.mark.parametrize(("module", "methods"), PARSERS.items())
def test_each_record_kind_parses_in_its_own_module(module, methods):
    package = importlib.import_module("taskmanager.renderers.importers")
    home = importlib.import_module(f"taskmanager.renderers.importers.{module}")
    mixin = getattr(home, MIXIN_HOMES[module])
    for method in methods:
        assert method in vars(mixin)
        assert getattr(package.BulkImporter, method) is not None


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.renderers.importers") - imported_through(
        "taskmanager.renderers.importers"
    )
    assert not extra, sorted(extra)
