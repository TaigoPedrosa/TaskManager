import importlib

import pytest
from support.reexports import imported_through, reexports

HOMES = {
    "__init__": {
        "Claims",
    },
    "close": {
        "_line",
        "_numbers",
        "_verdict",
    },
    "codegraph": {
        "CODEGRAPH_BUDGET",
        "CODEGRAPH_INIT_TIMEOUT",
        "CODEGRAPH_TIMEOUT",
        "CodegraphUnavailable",
        "_NO_USERS",
        "_SYMBOL_LINE",
        "_USED_BY",
        "_codegraph",
        "_dependents",
        "_exclusive",
        "_init_once",
        "_left",
        "_reaches",
        "_seed_index",
        "_symbols",
        "_users",
        "codegraph_lines",
    },
    "core": {
        "Blocker",
        "DecisionSpec",
        "LIVE_JOBS",
        "LandingJobs",
        "SyncPair",
        "UnknownHarness",
        "_FAILED_BECAUSE",
        "_INVESTIGATION_NOTE",
        "_STALLED",
        "_UNFINISHED_INVESTIGATION",
        "_UnmovedBranches",
        "_log",
        "_nothing",
        "_stop_process",
        "require_harness",
    },
    "findings": {
        "_hash_of",
        "_same_claim",
    },
    "result": {
        "ClaimResult",
    },
    "sweep": {
        "RedTarget",
        "_pid_gone",
    },
    "verify": {
        "Verified",
    },
    "worktrees": {
        "squash_lines",
    },
}

MIXINS = {
    "start": "ClaimsStart",
    "worktrees": "ClaimsWorktrees",
    "close": "ClaimsClose",
    "verify": "ClaimsVerify",
    "findings": "ClaimsFindings",
    "sweep": "ClaimsSweep",
    "repair": "ClaimsRepair",
    "sync": "ClaimsSync",
}

PACKAGE = "taskmanager.engine.claims"


@pytest.mark.parametrize(("module", "names"), HOMES.items())
def test_each_name_lives_in_the_submodule_of_its_subject(module, names):
    home = importlib.import_module(PACKAGE if module == "__init__" else f"{PACKAGE}.{module}")
    for name in names:
        assert hasattr(home, name), f"{PACKAGE}.{module} has no {name}"


@pytest.mark.parametrize(("module", "mixin"), MIXINS.items())
def test_claims_is_composed_from_the_mixin_of_each_concern(module, mixin):
    package = importlib.import_module(PACKAGE)
    home = importlib.import_module(f"{PACKAGE}.{module}")
    assert issubclass(package.Claims, getattr(home, mixin))


def test_the_package_re_exports_only_what_src_imports_from_it():
    extra = reexports(PACKAGE) - imported_through(PACKAGE)
    assert not extra, sorted(extra)
