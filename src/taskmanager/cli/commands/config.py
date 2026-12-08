import json
import sys
from pathlib import Path
from typing import Annotated, Any

import typer
from rich import print
from rich.markup import escape

from taskmanager.cli.app import config_app
from taskmanager.cli.common import (
    _config_store,
    _emit,
    _get_container,
    _get_root,
    _record_ledger,
    _refusing,
    _user_errors,
)
from taskmanager.engine.config import ConfigStore


@config_app.command("list")
def config_list(
    json_output: Annotated[bool, typer.Option("--json", help="Output as JSON")] = False,
    yaml_output: Annotated[bool, typer.Option("--yaml", help="Output as YAML")] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Every key with its effective value and where it came from (flag, env, config, default)."""
    root = _get_root(path)
    with _user_errors():
        effective = ConfigStore(root).effective()
    if json_output or yaml_output:
        _emit(
            [{"key": k, "value": r.value, "source": r.source} for k, r in effective.items()],
            yaml_output,
        )
        return
    for key, resolved in effective.items():
        sys.stdout.write(f"{key} = {_config_text(resolved.value)}  ({resolved.source})\n")


def _config_text(value: Any) -> str:
    """A mapping or list prints as JSON, which a script parses; a Python repr parses nowhere."""
    if value is None:
        return ""
    if isinstance(value, dict | list):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


@config_app.command("get")
def config_get(
    key: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a key's effective value."""
    root = _get_root(path)
    with _user_errors():
        value = ConfigStore(root).resolve(key).value
    sys.stdout.write(f"{_config_text(value)}\n")


@config_app.command("set", context_settings={"ignore_unknown_options": True})
def config_set(
    key: str,
    value: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Write a key to .taskmanager/config.yaml; dotted keys under repos merge."""
    root = _get_root(path)
    with _user_errors(), _refusing():
        _config_store(root).set(key, value)
    _record_ledger(_get_container(root), "config set", "config", payload={"key": key})
    print(f"[green]Set {escape(key)}[/green]")


@config_app.command("unset")
def config_unset(
    key: str,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Remove a key from .taskmanager/config.yaml, back to its default."""
    root = _get_root(path)
    with _user_errors(), _refusing():
        _config_store(root).unset(key)
    _record_ledger(_get_container(root), "config unset", "config", payload={"key": key})
    print(f"[green]Unset {escape(key)}[/green]")
