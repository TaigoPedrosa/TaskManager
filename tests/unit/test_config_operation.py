from pathlib import Path
from typing import Any

import pytest
import yaml

from taskmanager.engine.config import ConfigError, ConfigStore
from taskmanager.engine.operations import OperationError
from taskmanager.engine.operations.config import (
    editable_keys,
    set_config,
    unset_config,
    web_editable,
)


class Recorder:
    def __init__(self, store: ConfigStore) -> None:
        self.store = store
        self.calls: list[tuple[str, dict[str, Any], bytes]] = []

    def __call__(self, command: str, payload: dict[str, Any]) -> None:
        self.calls.append((command, payload, self.store.path.read_bytes()))


@pytest.fixture
def store(estate: Path) -> ConfigStore:
    found = ConfigStore(estate)
    found.path.unlink(missing_ok=True)
    return found


def test_set_and_unset_record_once_after_the_file_holds_the_change(store: ConfigStore) -> None:
    record = Recorder(store)
    set_config(store, "dispatch.wave_size", "6", record)
    [(command, payload, written)] = record.calls
    assert (command, payload) == ("config set", {"key": "dispatch.wave_size"})
    assert yaml.safe_load(written) == {"dispatch": {"wave_size": 6}}

    set_config(store, "name", "tm", record)
    record.calls.clear()
    unset_config(store, "name", record)
    [(command, payload, written)] = record.calls
    assert (command, payload) == ("config unset", {"key": "name"})
    assert yaml.safe_load(written) == {"dispatch": {"wave_size": 6}}


def test_a_refused_write_leaves_the_file_and_records_nothing(store: ConfigStore) -> None:
    record = Recorder(store)
    set_config(store, "dispatch.slots", "10", record)
    set_config(store, "repos.core.gates.main.command", "make", record)
    record.calls.clear()
    before = store.path.read_bytes()

    def refuse(_before: object, _after: object) -> None:
        raise OperationError("no branch moves")

    guarded = ConfigStore(store.path.parent.parent, refuse)
    for key, raw in (("nonsense.key", "1"), ("dispatch.wave_size", "11")):
        with pytest.raises(ConfigError):
            set_config(store, key, raw, record)
    with pytest.raises(OperationError):
        set_config(guarded, "repos.core.default_branch", "dev", record)
    assert store.path.read_bytes() == before
    assert record.calls == []


STORED = {
    "repos": {"core": {"gates": {"main": {"command": "make"}}}, "a.b": {}},
    "harnesses": {"codex": {"models": {"strong": "x"}}},
}


@pytest.mark.parametrize(
    "key",
    [
        "dispatch.slots",
        "dispatch.wave_size",
        "harness",
        "models.default",
        "max_fix_rounds.task",
        "verify_budget",
        "name",
        "archive.automatically_after_hours",
        "codegraph.cache_commits",
        "db.busy_timeout",
        "embeddings.dimensions",
        "repos.core.default_branch",
        "repos.core.codegraph",
        "repos.core.gates.main.budget",
        "repos.a.b.default_branch",
        "harnesses.codex.models.light",
    ],
)
def test_the_browser_may_write_the_listed_keys(key: str) -> None:
    assert web_editable(key, STORED)
    assert key in editable_keys(STORED)


@pytest.mark.parametrize(
    "key",
    [
        "repos.core.gates.main.command",
        "repos.core.gates.main.rerun",
        "repos.core.after_merge",
        "run_wrapper",
        "repos.core.push",
        "repos.core.remote",
        "worktree_dir",
        "embeddings.provider",
        "embeddings.model",
        "embeddings.base_url",
        "embeddings.api_key_env",
        "lease_ttl",
        "repo_order",
        "repos.core.unlocked_files",
        "repos.other.default_branch",
        "repos.core.gates.parent.budget",
        "repos.core.gates.main",
        "harnesses.other.models.light",
        "repos.a.gates.default_branch",
        "unknown",
    ],
)
def test_the_browser_may_not_write_the_rest(key: str) -> None:
    assert not web_editable(key, STORED)
    assert key not in editable_keys(STORED)


def test_a_stored_gate_s_junit_glob_is_not_browser_writable() -> None:
    assert not web_editable("repos.core.gates.main.junit", STORED)
    assert "repos.core.gates.main.junit" not in editable_keys(STORED)


def test_editable_keys_name_each_stored_repo_gate_and_harness() -> None:
    keys = editable_keys(STORED)
    assert "repos.core.gates.main.test_budget" in keys
    assert "repos.core.default_branch" in keys
    assert "harnesses.codex.models.standard" in keys
    assert not any(k.startswith("repos.other") for k in keys)


def test_stored_is_the_file_as_written_without_inert_keys(store: ConfigStore) -> None:
    store.path.write_text("dispatch:\n  wave_size: 12\n  tick_min: 3\nreview:\n  blind: true\n")
    assert store.stored() == {"dispatch.wave_size": 12}
