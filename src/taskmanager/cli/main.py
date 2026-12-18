import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path
from typing import Annotated

import typer
from rich.markup import escape
from typer._click.core import Context as _ClickContext
from typer.core import TyperGroup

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
from taskmanager.db.ledger_repo import LedgerRepository
from taskmanager.engine import guides
from taskmanager.engine.config import LEASE_TTL_DEFAULTS, ConfigStore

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


class _GuideGroup(TyperGroup):
    """`tm guide add|edit|remove` are verbs; any other first word is a topic."""

    def parse_args(self, ctx: _ClickContext, args: list[str]) -> list[str]:
        if not args or (args[0] not in self.commands and args[0] not in ctx.help_option_names):
            args = ["topic", *args]
        return super().parse_args(ctx, args)


guide_app = typer.Typer(
    cls=_GuideGroup,
    name="guide",
    help=(
        "How to work with tm, by role. Built-in guidance first, then the project's addendum.\n\n"
        "The addendum is the file `.taskmanager/guides/<topic>.md`, written with\n"
        "`tm guide add|edit|remove <topic>`, so a project's conventions are recorded as events.\n"
        "With the codegraph CLI on PATH, implement, fix, review and plan also carry how to use\n"
        "it, between the two; `tm guide codegraph` prints that usage alone."
    ),
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(guide_app)


@guide_app.command("topic", hidden=True)
def guide_topic(
    topic: Annotated[str | None, typer.Argument(help="Topic; omit to list them")] = None,
    builtin_only: Annotated[
        bool, typer.Option("--builtin", help="Only the guidance shipped with tm")
    ] = False,
    project_only: Annotated[
        bool, typer.Option("--project", help="Only this project's addendum")
    ] = False,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Print a guide: the built-in text, the codegraph block, then the project's file."""
    from importlib.resources import files

    topics = _guide_topics()
    root = _get_root(path, must_exist=False)
    held = guides.roles(root)
    if topic is None:
        last: dict[str, str] = {}
        if held:
            for role, writes in guides.history(_get_container(path).get(LedgerRepository)).items():
                if role in held:
                    w = writes[-1]
                    last[role] = f" [last written by {w.by} at {w.at.isoformat()}]"
        for name, blurb in topics.items():
            marker = " (+ project addendum)" if name in held else ""
            sys.stdout.write(f"{name}: {blurb}{marker}{last.get(name, '')}\n")
        for name in sorted(set(held) - set(topics)):
            sys.stdout.write(f"{name}: (project topic){last.get(name, '')}\n")
        return
    overlay = guides.read(root, topic)
    if topic not in topics and overlay is None:
        raise typer.BadParameter(f"no guide '{topic}'; topics: {', '.join(topics)}")
    parts: list[str] = []
    if topic in topics and not project_only:
        if topic == "codegraph":
            text = _codegraph_sections()["general"]
        else:
            text = files("taskmanager").joinpath(f"guides/{topic}.md").read_text(encoding="utf-8")
        text = _render_guide(text, root)
        parts.append(text)
        block = _codegraph_blocks().get(topic)
        if block is not None and shutil.which("codegraph") is not None:
            parts.append(block)
    if overlay is not None and not builtin_only:
        parts.append(overlay)
    sys.stdout.write("\n\n---\n\n".join(p.rstrip("\n") for p in parts) + "\n")


_GuideWhy = Annotated[str, typer.Option("--why", help="Why the guide changes")]
_GuideBy = Annotated[
    str | None, typer.Option("--by", help="Who writes it; $TM_SESSION when absent")
]


def _write_guide(
    verb: str, role: str, file: Path | None, why: str, by: str | None, path: Path | None
) -> None:
    root = _get_root(path)
    writer = by or os.environ.get("TM_SESSION") or None
    try:
        if writer is None:
            raise guides.GuideError("name the writer with --by, or set TM_SESSION")
        text = None
        if file is not None:
            try:
                text = file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise guides.GuideError(f"cannot read {file}: {exc}") from exc
        _get_container(path)
        guides.write(root, role, text, writer, why, verb)
    except guides.GuideError as exc:
        _stderr.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc


@guide_app.command("add")
def guide_add(
    role: str,
    file: Annotated[Path, typer.Option("--file", help="The guide's text")],
    why: _GuideWhy,
    by: _GuideBy = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Create the project's guide for a role from a file."""
    _write_guide("add", role, file, why, by, path)


@guide_app.command("edit")
def guide_edit(
    role: str,
    file: Annotated[Path, typer.Option("--file", help="The guide's new text")],
    why: _GuideWhy,
    by: _GuideBy = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Replace the project's guide for a role with a file."""
    _write_guide("edit", role, file, why, by, path)


@guide_app.command("remove")
def guide_remove(
    role: str,
    why: _GuideWhy,
    by: _GuideBy = None,
    path: Annotated[Path | None, typer.Option("--path", "-C")] = None,
) -> None:
    """Delete the project's guide for a role."""
    _write_guide("remove", role, None, why, by, path)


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
