import importlib

import pytest
from support.reexports import imported_through, reexports

HOMES = {
    "model": {
        "DECISION_STATUS_LABELS",
        "DecisionAnswer",
        "DecisionData",
        "DecisionOption",
        "_note",
        "read_decision",
        "write_decision",
    },
    "failed": {
        "in_play",
        "is_stranded",
        "last_owner_decision",
        "open_failed_decision",
        "open_stranded_decision",
        "set_aside_closure",
        "set_aside_with",
        "strand",
        "stranded_dependents",
        "withdraw_moot_stranded",
    },
    "effects": {
        "_NOTE_SECTION",
        "_REACHES",
        "_children_all_completed",
        "_open_decisions_on",
        "apply_effect",
        "chosen_effect",
    },
}


@pytest.mark.parametrize(("module", "names"), HOMES.items())
def test_each_name_lives_in_the_submodule_of_its_subject(module, names):
    home = importlib.import_module(f"taskmanager.engine.decisions.{module}")
    for name in names:
        assert hasattr(home, name)


def test_the_package_re_exports_only_what_src_imports_from_it() -> None:
    extra = reexports("taskmanager.engine.decisions") - imported_through(
        "taskmanager.engine.decisions"
    )
    assert not extra, sorted(extra)
