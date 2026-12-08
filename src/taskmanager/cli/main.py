import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape

import taskmanager.cli.commands  # noqa: F401
from taskmanager.cli.app import app
from taskmanager.cli.common import (
    _get_container,
    _get_root,
    _stderr,
)
from taskmanager.core.status import (
    Action,
)
from taskmanager.db.connection import (
    StateSchemaTooNew,
    StateSchemaTooOld,
)
from taskmanager.db.node_repo import NodeRepository
from taskmanager.engine.config import LEASE_TTL_DEFAULTS, ConfigStore
from taskmanager.engine.operations import GUIDE_NODE

__all__ = ["app", "main"]

_GUIDE_TOKEN = re.compile(r"\{\{([a-z_.]+)\}\}")


def _guide_token_values(root: Path) -> dict[str, str]:
    """Each `{{token}}` a guide may use -> the effective config value it prints."""
    store = ConfigStore(root)
    values = {k: r.value for k, r in store.effective().items()}
    slots = values["dispatch.slots"]
    tokens = {
        "slots": slots,
        "max_strong": values["dispatch.max_strong"],
        "max_standard": min(values["dispatch.max_standard"] or slots, slots),
        "max_light": min(values["dispatch.max_light"] or slots, slots),
        "wave_size": values["dispatch.wave_size"],
    }
    for key in (
        "verify_timeout",
        "verify_jobs",
        "verify_budget",
        "max_step_failures",
        "max_investigations",
        "max_merge_attempts",
        "max_fix_rounds.task",
        "max_fix_rounds.container",
        "db.busy_timeout",
    ):
        tokens[key] = values[key]
    for action in LEASE_TTL_DEFAULTS:
        tokens[f"lease_ttl.{action}"] = store.lease_ttl(Action(action))
    return {name: str(value) for name, value in tokens.items()}


def _render_guide(text: str, root: Path) -> str:
    # A regex over known tokens, not str.format: a guide's own literal braces (a code span like
    # `{...}`) must print as written.
    values = _guide_token_values(root)
    return _GUIDE_TOKEN.sub(lambda m: values.get(m.group(1), m.group(0)), text)


def _guide_topics() -> dict[str, str]:
    """Built-in topic -> one-line description (the first sentence after the title)."""
    from importlib.resources import files

    topics: dict[str, str] = {}
    for entry in sorted(files("taskmanager").joinpath("guides").iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".md"):
            lines = [ln.strip() for ln in entry.read_text(encoding="utf-8").splitlines()]
            body = next((ln for ln in lines[1:] if ln), "")
            topics[entry.name[: -len(".md")]] = body.split(". ")[0].rstrip(".")
    return topics


def _codegraph_sections() -> dict[str, str]:
    """Heading -> body of each `## <heading>` section of the codegraph guide."""
    from importlib.resources import files

    text = files("taskmanager").joinpath("guides/codegraph.md").read_text(encoding="utf-8")
    parts = re.split(r"^## (\w+)\n", text, flags=re.MULTILINE)[1:]
    return {name: body.strip() for name, body in zip(parts[::2], parts[1::2], strict=True)}


def _codegraph_blocks() -> dict[str, str]:
    """Role -> the codegraph block `tm guide <role>` appends: the general section, then the role's."""
    sections = _codegraph_sections()
    general = sections.pop("general")
    return {role: f"{general}\n\n{body}" for role, body in sections.items()}


@app.command("guide")
def guide(
    topic: Annotated[str | None, typer.Argument(help="Topic; omit to list them")] = None,
    builtin_only: Annotated[
        bool, typer.Option("--builtin", help="Only the guidance shipped with tm")
    ] = False,
    project_only: Annotated[
        bool, typer.Option("--project", help="Only this project's addendum")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """How to work with tm, by role. Built-in guidance first, then the project's addendum.

    The addendum is the section named after the topic on the node `guide`
    (`tm section set guide:<topic> --file ...`), so a project's conventions live and version with
    its tasks. With the codegraph CLI on PATH, implement, fix, review and plan also carry how to
    use it, between the two; `tm guide codegraph` prints that usage alone.
    """
    from importlib.resources import files

    topics = _guide_topics()
    try:
        overlay_repo: NodeRepository | None = _get_container(_get_root(path)).get(NodeRepository)
    except typer.BadParameter:
        overlay_repo = None
    if topic is None:
        overlay_keys = (
            {sec.section_key for sec in overlay_repo.get_all_sections(GUIDE_NODE)}
            if overlay_repo
            else set()
        )
        for name, blurb in topics.items():
            marker = " (+ project addendum)" if name in overlay_keys else ""
            sys.stdout.write(f"{name}: {blurb}{marker}\n")
        for name in sorted(overlay_keys - set(topics)):
            sys.stdout.write(f"{name}: (project topic)\n")
        return
    overlay = overlay_repo.get_section(GUIDE_NODE, topic) if overlay_repo else None
    if topic not in topics and overlay is None:
        raise typer.BadParameter(f"no guide '{topic}'; topics: {', '.join(topics)}")
    parts: list[str] = []
    if topic in topics and not project_only:
        if topic == "codegraph":
            text = _codegraph_sections()["general"]
        else:
            text = files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8")
        text = _render_guide(text, _get_root(path, must_exist=False))
        parts.append(text)
        block = _codegraph_blocks().get(topic)
        if block is not None and shutil.which("codegraph") is not None:
            parts.append(block)
    if overlay is not None and not builtin_only:
        parts.append(overlay.content)
    sys.stdout.write("\n\n---\n\n".join(p.rstrip("\n") for p in parts) + "\n")


def main() -> None:
    """The console entry: a state.db at another schema than this tm's can surface from whichever
    command opens it first, so it is refused here, once, as its message and exit 1."""
    try:
        app()
    except (StateSchemaTooNew, StateSchemaTooOld) as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise SystemExit(1) from exc
    except sqlite3.OperationalError as exc:
        if "database is locked" not in str(exc):
            raise
        words = [a for a in sys.argv[1:] if not a.startswith("-")][:2]
        _stderr.print(
            escape(
                f"tm {' '.join(words)}: state.db is locked by another writer past "
                "db.busy_timeout; nothing was written, retry (tm config set db.busy_timeout <s>)"
            ),
            highlight=False,
        )
        raise SystemExit(75) from exc


if __name__ == "__main__":
    main()
