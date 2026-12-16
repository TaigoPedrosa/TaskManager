import hashlib
import os
from pathlib import Path
from typing import Any

from taskmanager.engine.config import ENV_VARS, ConfigStore
from taskmanager.engine.operations.config import editable_keys


def config_hash(root: Path) -> str:
    """The sha256 of the stored file's bytes, `""` while there is no file."""
    path = ConfigStore(root).path
    raw = path.read_bytes() if path.exists() else b""
    return hashlib.sha256(raw).hexdigest() if raw else ""


def settings_document(root: Path) -> dict[str, Any]:
    """What `config.yaml` holds, the variables that override keys, and the keys the browser may
    write. Raises `ConfigError` while the file does not parse."""
    store = ConfigStore(root)
    stored = store.stored()
    repos = stored.get("repos")
    harnesses = stored.get("harnesses")
    return {
        "stored": stored,
        "env": {key: name for key, name in ENV_VARS.items() if os.environ.get(name)},
        "editable": editable_keys(stored),
        "repos": sorted(repos) if isinstance(repos, dict) else [],
        "harnesses": sorted(harnesses) if isinstance(harnesses, dict) else [],
        "hash": config_hash(root),
    }
