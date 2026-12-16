from collections.abc import Callable, Mapping
from typing import Any, Final

from taskmanager.engine.config import (
    GATE_KEYS,
    TIERS,
    ConfigStore,
    _harness_key,
    _repo_key,
)

Record = Callable[[str, dict[str, Any]], None]

_EDITABLE_KEYS: Final = frozenset(
    {
        "dispatch.slots",
        "dispatch.wave_size",
        "dispatch.max_strong",
        "dispatch.max_standard",
        "dispatch.max_light",
        "harness",
        "models.default",
        "models.merge",
        "max_fix_rounds.task",
        "max_fix_rounds.container",
        "max_merge_attempts",
        "max_step_failures",
        "max_investigations",
        "red_target_decision_after",
        "verify_jobs",
        "verify_timeout",
        "verify_budget",
        "condition_ttl",
        "condition_timeout",
        "name",
        "archive.automatically_after_hours",
        "codegraph.cache_commits",
        "db.busy_timeout",
        "embeddings.dimensions",
    }
)

# A command, a path or a remote a repository, gate or harness runs or reaches stays out: the
# page is served to other machines, so a write from it never decides what the estate executes.
# A gate's junit glob is such a path: the gate unlinks every file it matches before each run.
_GATE_EDITABLE: Final = tuple(
    field for field in GATE_KEYS if field not in {"command", "rerun", "junit"}
)
_REPO_EDITABLE: Final = ("default_branch", "codegraph")


def set_config(store: ConfigStore, key: str, raw: str, record: Record) -> None:
    store.set(key, raw)
    record("config set", {"key": key})


def unset_config(store: ConfigStore, key: str, record: Record) -> None:
    store.unset(key)
    record("config unset", {"key": key})


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def web_editable(key: str, stored: Mapping[str, Any]) -> bool:
    """Whether the browser may write `key`, given the stored flat document."""
    if key in _EDITABLE_KEYS:
        return True
    found = _repo_key(key)
    if found is not None:
        repos = _mapping(stored.get("repos"))
        if found.repo not in repos:
            return False
        entry = _mapping(repos[found.repo])
        if found.path in {(leaf,) for leaf in _REPO_EDITABLE}:
            return True
        if len(found.path) == 3 and found.path[0] == "gates":
            _, gate, field = found.path
            return field in _GATE_EDITABLE and gate in _mapping(entry.get("gates"))
        return False
    harness = _harness_key(key)
    return harness is not None and harness[0] in _mapping(stored.get("harnesses"))


def editable_keys(stored: Mapping[str, Any]) -> list[str]:
    keys = set(_EDITABLE_KEYS)
    for repo, entry in _mapping(stored.get("repos")).items():
        keys.update(f"repos.{repo}.{leaf}" for leaf in _REPO_EDITABLE)
        for gate in _mapping(_mapping(entry).get("gates")):
            keys.update(f"repos.{repo}.gates.{gate}.{field}" for field in _GATE_EDITABLE)
    for name in _mapping(stored.get("harnesses")):
        keys.update(f"harnesses.{name}.models.{tier}" for tier in TIERS)
    return sorted(key for key in keys if web_editable(key, stored))
